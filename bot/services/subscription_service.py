import logging
import hashlib
from sqlalchemy import select
from urllib.parse import urlsplit
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, List, Tuple
from aiogram import Bot
from bot.middlewares.i18n import JsonI18n

from db.dal import user_dal, subscription_dal, promo_code_dal, user_billing_dal, payment_dal, lte_dal
from bot.utils.date_utils import add_months, as_utc
from bot.utils.config_link import prepare_config_links
from db.models import User, Subscription

from config.settings import Settings
from .referral_service import get_payment_referral
from .panel_api_service import (
    PanelApiService,
    extract_panel_user_ref,
    panel_username_for_telegram_id,
)


def subscription_reset_marker(panel_user: Dict[str, Any]) -> Optional[str]:
    """Fingerprint resettable identity without persisting a subscription key/URL."""
    identity = panel_user.get("shortUuid") or panel_user.get("subscriptionUuid")
    if not identity and panel_user.get("subscriptionUrl"):
        try:
            url = urlsplit(panel_user["subscriptionUrl"])
        except ValueError:
            return None
        identity = url.path + "?" + url.query
    if not identity:
        return None
    return hashlib.sha256(str(identity).encode()).hexdigest()


class SubscriptionService:

    def __init__(
        self,
        settings: Settings,
        panel_service: PanelApiService,
        bot: Optional[Bot] = None,
        i18n: Optional[JsonI18n] = None,
    ):
        self.settings = settings
        self.panel_service = panel_service
        self.bot = bot
        self.i18n = i18n

    async def get_user_language(self, session: AsyncSession, user_id: int) -> str:
        user_record = await user_dal.get_user_by_id(session, user_id)
        return (
            user_record.language_code
            if user_record and user_record.language_code
            else self.settings.DEFAULT_LANGUAGE
        )

    async def has_had_any_subscription(self, session: AsyncSession, user_id: int) -> bool:
        return await subscription_dal.has_any_subscription_for_user(session, user_id)

    async def reset_subscription_keys(
        self, session: AsyncSession, user_id: int, panel_user_ref: str,
        *, previous_marker: Optional[str] = None, require_hwid_cleanup: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Shared manual/limiter reset. Caller owns the transaction.

        A durable previous_marker lets a retry recognize an accepted revoke whose
        response or subsequent DB commit was lost, instead of rotating twice.
        Neither expiry nor panel traffic counters/LTE credit are modified.
        """
        user = await session.scalar(select(User).where(User.user_id == user_id).with_for_update())
        sub = await subscription_dal.get_subscription_for_panel_ref(session, panel_user_ref)
        if user is None or (sub is not None and sub.user_id != user_id):
            return None
        if sub is None:
            # My subscription supports linked panel accounts before their local
            # history is imported. Preserve manual reset for that case too.
            has_rows = await session.scalar(select(Subscription.subscription_id).where(
                Subscription.panel_user_uuid == panel_user_ref).limit(1))
            if user.panel_user_uuid != panel_user_ref or has_rows is not None:
                return None
        panel_user = await self.panel_service.get_user_by_ref(panel_user_ref)
        if not panel_user or extract_panel_user_ref(panel_user) != panel_user_ref:
            return None
        if panel_user.get("telegramId") not in (None, 0, user_id):
            return None
        if sub is not None:
            token = panel_user.get("subscriptionUuid") or panel_user.get("shortUuid")
            sub = await subscription_dal.get_subscription_for_panel_ref(session, panel_user_ref, token)
            if sub is None or sub.user_id != user_id:
                return None
        current_marker = subscription_reset_marker(panel_user)
        if current_marker is None:
            return None
        if previous_marker is None or previous_marker == current_marker:
            await self.panel_service.revoke_user_subscription(panel_user_ref)
            panel_user = await self.panel_service.get_user_by_ref(panel_user_ref)
            if not panel_user or subscription_reset_marker(panel_user) in (None, current_marker):
                return None
            if (extract_panel_user_ref(panel_user) != panel_user_ref
                    or panel_user.get("telegramId") not in (None, 0, user_id)):
                return None
        try:
            remaining_devices = await self.panel_service.delete_all_user_hwid_devices(panel_user_ref)
            if require_hwid_cleanup and remaining_devices is None:
                return None
        except Exception:
            if require_hwid_cleanup:
                raise
            # Preserve the existing manual reset's best-effort HWID cleanup.
            logging.warning("HWID cleanup failed after subscription key reset")
        token = panel_user.get("subscriptionUuid") or panel_user.get("shortUuid")
        if token and sub is not None:
            await subscription_dal.update_subscription(session, sub.subscription_id,
                                                       {"panel_subscription_uuid": token})
        return panel_user

    async def has_active_subscription(self, session: AsyncSession, user_id: int) -> bool:
        """Return True if user currently has an active subscription (end_date in future)."""
        try:
            user_record = await user_dal.get_user_by_id(session, user_id)
            if not user_record or not user_record.panel_user_uuid:
                return False
            active_sub = await subscription_dal.get_active_subscription_by_user_id(
                session, user_id, user_record.panel_user_uuid
            )
            if not active_sub or not active_sub.end_date:
                return False
            from datetime import datetime, timezone
            return active_sub.is_active and active_sub.end_date > datetime.now(timezone.utc)
        except Exception:
            return False

    async def _notify_admin_panel_user_creation_failed(self, user_id: int):
        if not self.bot or not self.i18n or not self.settings.ADMIN_IDS:
            return
        admin_lang = self.settings.DEFAULT_LANGUAGE
        _adm = lambda k, **kw: self.i18n.gettext(admin_lang, k, **kw)
        msg = _adm("admin_panel_user_creation_failed", user_id=user_id)
        for admin_id in self.settings.ADMIN_IDS:
            try:
                await self.bot.send_message(admin_id, msg)
            except Exception as e:
                logging.error(
                    f"Failed to notify admin {admin_id} about panel user creation failure: {e}"
                )

    async def _get_or_create_panel_user_link_details(
        self, session: AsyncSession, user_id: int, db_user: Optional[User] = None
    ) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
        if not db_user:
            db_user = await user_dal.get_user_by_id(session, user_id)

        if not db_user:
            logging.error(
                f"_get_or_create_panel_user_link_details: User {user_id} not found in local DB. Cannot proceed."
            )
            return None, None, None, False

        default_squads = self.settings.parsed_user_squad_uuids
        if getattr(self.settings, "LTE_ENFORCEMENT_ENABLED", False):
            from db.models import LteAccount
            account = await session.get(LteAccount, user_id)
            if account is None or account.managed:
                lte_squads = self.settings.parsed_lte_squad_uuids
                default_squads = [s for s in (default_squads or []) if s not in lte_squads]

        current_local_panel_uuid = db_user.panel_user_uuid
        panel_username_on_panel_standard = panel_username_for_telegram_id(user_id)

        panel_user_obj_from_api = None
        panel_user_created_or_linked_now = False

        panel_users_by_tg_id_list = await self.panel_service.get_users_by_filter(
            telegram_id=user_id
        )
        if panel_users_by_tg_id_list and len(panel_users_by_tg_id_list) == 1:
            panel_user_obj_from_api = panel_users_by_tg_id_list[0]
            logging.info(
                f"Found panel user by telegramId {user_id}: panel id "
                f"{extract_panel_user_ref(panel_user_obj_from_api)}, "
                f"Username: {panel_user_obj_from_api.get('username')}"
            )
        elif panel_users_by_tg_id_list and len(panel_users_by_tg_id_list) > 1:
            logging.error(
                f"CRITICAL: Multiple panel users found for telegramId {user_id}. Manual intervention needed."
            )
            return None, None, None, False

        if not panel_user_obj_from_api:
            # The panel has no user carrying this telegramId. Before creating a
            # duplicate, try the username this bot always provisions under —
            # this also recovers users whose telegramId was cleared on the panel.
            fetched_by_username_list = await self.panel_service.get_users_by_filter(
                username=panel_username_on_panel_standard
            )
            if fetched_by_username_list and len(fetched_by_username_list) == 1:
                panel_user_obj_from_api = fetched_by_username_list[0]
                logging.info(
                    f"Found panel user by username '{panel_username_on_panel_standard}' "
                    f"for TG user {user_id}."
                )

        if not panel_user_obj_from_api:
            if current_local_panel_uuid:

                logging.info(
                    f"User {user_id} (local panel ref: {current_local_panel_uuid}) not found on panel by TG ID or username. Fetching by panel ref."
                )
                panel_user_obj_from_api = await self.panel_service.get_user_by_ref(
                    current_local_panel_uuid
                )
                if not panel_user_obj_from_api:
                    logging.warning(
                        f"Local panel_uuid {current_local_panel_uuid} for TG user {user_id} also not found on panel. User might be deleted from panel or UUID desynced."
                    )
                    logging.info(
                        f"Creating new panel user '{panel_username_on_panel_standard}' for TG user {user_id}."
                    )
                    creation_response = await self.panel_service.create_panel_user(
                        username_on_panel=panel_username_on_panel_standard,
                        telegram_id=user_id,
                        specific_squad_uuids=default_squads,
                        external_squad_uuid=self.settings.parsed_user_external_squad_uuid,
                        default_traffic_limit_bytes=self.settings.user_traffic_limit_bytes,
                        default_traffic_limit_strategy="NO_RESET",
                    )
                    if (
                        creation_response
                        and not creation_response.get("error")
                        and creation_response.get("response")
                    ):
                        panel_user_obj_from_api = creation_response.get("response")
                        panel_user_created_or_linked_now = True
                    else:
                        await self._notify_admin_panel_user_creation_failed(user_id)
                        return None, None, None, False

            else:

                logging.info(
                    f"No panel user by TG ID & no local panel_uuid for TG user {user_id}. Creating new panel user '{panel_username_on_panel_standard}'."
                )
                creation_response = await self.panel_service.create_panel_user(
                    username_on_panel=panel_username_on_panel_standard,
                    telegram_id=user_id,
                    specific_squad_uuids=default_squads,
                    external_squad_uuid=self.settings.parsed_user_external_squad_uuid,
                    default_traffic_limit_bytes=self.settings.user_traffic_limit_bytes,
                    default_traffic_limit_strategy="NO_RESET",
                )
                if (
                    creation_response
                    and not creation_response.get("error")
                    and creation_response.get("response")
                ):
                    panel_user_obj_from_api = creation_response.get("response")
                    panel_user_created_or_linked_now = True

                elif PanelApiService._error_code(creation_response) == "A019":
                    # A019 = USER_USERNAME_ALREADY_EXISTS. `_request` nests the
                    # code under "details" for non-2xx answers, so read it via
                    # the helper rather than off the top level.
                    logging.warning(
                        f"Panel user '{panel_username_on_panel_standard}' already exists (errorCode A019). Fetching by username."
                    )
                    fetched_by_username_list = (
                        await self.panel_service.get_users_by_filter(
                            username=panel_username_on_panel_standard
                        )
                    )
                    if fetched_by_username_list and len(fetched_by_username_list) == 1:
                        panel_user_obj_from_api = fetched_by_username_list[0]

                if not panel_user_obj_from_api:
                    logging.error(
                        f"Failed to create or link panel user for TG_ID {user_id} with panel username '{panel_username_on_panel_standard}'. Response: {creation_response if 'creation_response' in locals() else 'N/A'}"
                    )
                    await self._notify_admin_panel_user_creation_failed(user_id)
                    return None, None, None, False

        if not panel_user_obj_from_api:
            logging.error(
                f"Could not obtain panel user object for TG user {user_id} after all checks."
            )

            return (
                current_local_panel_uuid if current_local_panel_uuid else None,
                None,
                None,
                panel_user_created_or_linked_now,
            )

        actual_panel_uuid_from_api = extract_panel_user_ref(panel_user_obj_from_api)
        actual_panel_username_from_api = panel_user_obj_from_api.get("username")
        panel_telegram_id_from_api = panel_user_obj_from_api.get("telegramId")

        if not actual_panel_uuid_from_api:
            logging.error(
                f"Panel user object for TG user {user_id} carries no 'id'. Data: {panel_user_obj_from_api}"
            )
            return (
                current_local_panel_uuid,
                None,
                None,
                panel_user_created_or_linked_now,
            )

        needs_local_panel_uuid_update = False
        if current_local_panel_uuid is None and actual_panel_uuid_from_api:
            needs_local_panel_uuid_update = True
        elif (
            current_local_panel_uuid is not None
            and current_local_panel_uuid != actual_panel_uuid_from_api
        ):
            logging.warning(
                f"Local panel reference for user {user_id} ('{current_local_panel_uuid}') "
                f"differs from the panel's id ('{actual_panel_uuid_from_api}') for their telegramId. "
                f"Will attempt to update local to panel's version."
            )
            needs_local_panel_uuid_update = True

        if needs_local_panel_uuid_update:

            conflicting_user_record = await user_dal.get_user_by_panel_uuid(
                session, actual_panel_uuid_from_api
            )
            if conflicting_user_record and conflicting_user_record.user_id != user_id:
                logging.error(
                    f"CRITICAL CONFLICT: Panel UUID {actual_panel_uuid_from_api} (from panel for TG ID {user_id}) "
                    f"is ALREADY LINKED in local DB to a different TG User {conflicting_user_record.user_id}. "
                    f"Cannot update panel_user_uuid for user {user_id}. Manual data correction needed."
                )

                return None, None, None, False
            else:

                update_data_for_local_user = {
                    "panel_user_uuid": actual_panel_uuid_from_api
                }

                # Do not overwrite Telegram username with panel username.
                # Only update the local linkage to the panel reference here.
                await user_dal.update_user(session, user_id, update_data_for_local_user)
                # Existing subscription rows still carry the previous reference
                # (e.g. the pre-3.0 UUID). Re-bind them so lookups filtered by
                # panel reference keep finding the user's active subscription.
                if current_local_panel_uuid != actual_panel_uuid_from_api:
                    await subscription_dal.rebind_panel_user_reference(
                        session, user_id, actual_panel_uuid_from_api
                    )
                db_user.panel_user_uuid = actual_panel_uuid_from_api
                panel_user_created_or_linked_now = True
                current_local_panel_uuid = actual_panel_uuid_from_api
        else:

            pass

        panel_telegram_id_int = None
        if panel_telegram_id_from_api is not None:
            try:
                panel_telegram_id_int = int(panel_telegram_id_from_api)
            except ValueError:
                pass

        if (
            panel_user_obj_from_api
            and current_local_panel_uuid
            and panel_telegram_id_int != user_id
        ):
            logging.info(
                f"Panel user {current_local_panel_uuid} has telegramId '{panel_telegram_id_from_api}'. Updating on panel to '{user_id}'."
            )
            await self.panel_service.update_user_details_on_panel(
                current_local_panel_uuid,
                {"telegramId": user_id},
            )

        panel_sub_link_id = panel_user_obj_from_api.get(
            "subscriptionUuid"
        ) or panel_user_obj_from_api.get("shortUuid")
        panel_short_uuid = panel_user_obj_from_api.get("shortUuid")

        if not panel_sub_link_id and current_local_panel_uuid:
            logging.warning(
                f"No subscriptionUuid or shortUuid found on panel for panel_user_uuid {current_local_panel_uuid} (TG ID: {user_id})."
            )

        return (
            current_local_panel_uuid,
            panel_sub_link_id,
            panel_short_uuid,
            panel_user_created_or_linked_now,
        )

    async def activate_trial_subscription(
        self, session: AsyncSession, user_id: int
    ) -> Optional[Dict[str, Any]]:
        settings = self.settings
        if not settings.TRIAL_ENABLED or settings.TRIAL_DURATION_DAYS <= 0:
            return {
                "eligible": False,
                "activated": False,
                "message_key": "trial_feature_disabled",
            }

        db_user = await user_dal.get_user_by_id(session, user_id)
        if not db_user:
            logging.error(f"User {user_id} not found in DB, cannot activate trial.")
            return {
                "eligible": False,
                "activated": False,
                "message_key": "user_not_found_for_trial",
            }

        await lte_dal.lock_account(session, user_id)
        if await self.has_had_any_subscription(session, user_id):
            return {
                "eligible": False,
                "activated": False,
                "message_key": "trial_already_had_subscription_or_trial",
            }

        panel_user_uuid, panel_sub_link_id, panel_short_uuid, panel_user_created_now = (
            await self._get_or_create_panel_user_link_details(session, user_id, db_user)
        )

        if not panel_user_uuid or not panel_sub_link_id:
            logging.error(f"Failed to get panel link details for trial user {user_id}.")
            return {
                "eligible": True,
                "activated": False,
                "message_key": "trial_activation_failed_panel_link",
            }

        start_date = datetime.now(timezone.utc)
        end_date = start_date + timedelta(days=settings.TRIAL_DURATION_DAYS)

        await subscription_dal.deactivate_other_active_subscriptions(
            session, panel_user_uuid, panel_sub_link_id
        )

        trial_device_limit = settings.USER_HWID_DEVICE_LIMIT
        if settings.device_plans_active and settings.base_device_limit:
            trial_device_limit = settings.base_device_limit

        trial_sub_data = {
            "user_id": user_id,
            "panel_user_uuid": panel_user_uuid,
            "panel_subscription_uuid": panel_sub_link_id,
            "start_date": start_date,
            "end_date": end_date,
            "duration_months": 0,
            "is_active": True,
            "status_from_panel": "TRIAL",
            "traffic_limit_bytes": 0,
            "auto_renew_enabled": False,
            "hwid_device_limit": trial_device_limit,
        }
        try:
            trial_sub = await subscription_dal.upsert_subscription(session, trial_sub_data)
        except Exception as e_upsert:
            logging.error(
                f"Failed to upsert trial subscription for user {user_id}: {e_upsert}",
                exc_info=True,
            )
            await session.rollback()
            return {
                "eligible": True,
                "activated": False,
                "message_key": "trial_activation_failed_db",
            }

        panel_update_payload = self._build_panel_update_payload(
            panel_user_uuid=panel_user_uuid,
            expire_at=end_date,
            status="ACTIVE",
            traffic_limit_bytes=0,
            hwid_device_limit=trial_device_limit,
        )

        await lte_dal.credit(session, user_id, settings.trial_traffic_limit_bytes,
                             f"trial:{trial_sub.subscription_id}:{start_date.isoformat()}")
        from .lte_service import LteService
        panel_update_payload = await LteService(settings, self.panel_service).project_payload(
            session, user_id, panel_user_uuid, panel_update_payload)

        updated_panel_user = await self.panel_service.update_user_details_on_panel(
            panel_user_uuid, panel_update_payload
        )
        if not updated_panel_user or updated_panel_user.get("error"):
            logging.warning(
                f"Panel user details update FAILED for trial user {panel_user_uuid}. Response: {updated_panel_user}"
            )
            await session.rollback()
            return {
                "eligible": True,
                "activated": False,
                "message_key": "trial_activation_failed_panel_update",
            }

        await session.commit()

        final_subscription_url = updated_panel_user.get("subscriptionUrl")
        final_panel_short_uuid = updated_panel_user.get("shortUuid", panel_short_uuid)

        return {
            "eligible": True,
            "activated": True,
            "end_date": end_date,
            "days": settings.TRIAL_DURATION_DAYS,
            "traffic_gb": settings.TRIAL_TRAFFIC_LIMIT_GB,
            "panel_user_uuid": panel_user_uuid,
            "panel_short_uuid": final_panel_short_uuid,
            "subscription_url": final_subscription_url,
        }

    async def _activate_lte_topup(self, session, user_id, payment):
        user = await user_dal.get_user_by_id(session, user_id)
        if not user or not user.panel_user_uuid or payment.lte_traffic_bytes is None:
            return None
        account = await lte_dal.credit(session, user_id, payment.lte_traffic_bytes,
                                       f"payment:{payment.payment_id}", payment.payment_id)
        panel_user = await self.panel_service.get_user_by_ref(user.panel_user_uuid)
        if not panel_user or panel_user.get("error"):
            raise RuntimeError("Cannot synchronize LTE purchase with panel")
        from .lte_service import LteService
        lte = LteService(self.settings, self.panel_service, self.bot, self.i18n)
        if lte.enabled and account.managed:
            await lte.reconcile(session, user_id)
        from .promo_code_service import PromoCodeService
        promo = getattr(self, "promo_code_service", None) or PromoCodeService(
            self.settings, self, self.bot, self.i18n)
        await promo.consume_discount(session, user_id, payment.payment_id)
        return {
            "end_date": datetime.fromisoformat(panel_user["expireAt"].replace("Z", "+00:00")),
            "is_active": panel_user.get("status") == "ACTIVE",
            "panel_user_uuid": user.panel_user_uuid,
            "panel_short_uuid": panel_user.get("shortUuid"),
            "subscription_url": panel_user.get("subscriptionUrl"),
            "applied_promo_bonus_days": 0,
            "lte_remaining_bytes": account.remaining_bytes,
        }

    async def activate_subscription(
        self,
        session: AsyncSession,
        user_id: int,
        months: int,
        payment_amount: float,
        payment_db_id: int,
        promo_code_id_from_payment: Optional[int] = None,
        provider: str = "yookassa",
        sale_mode: str = "subscription",
        traffic_gb: Optional[float] = None,
        device_limit: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fulfill recorded invoice terms; offer arguments remain for call compatibility."""
        settings = self.settings
        payment = await payment_dal.get_payment_by_db_id(session, payment_db_id)
        if payment is None or payment.user_id != user_id:
            raise ValueError("Payment does not belong to the user")
        sale_mode = payment.product_type
        if sale_mode == "lte_topup":
            return await self._activate_lte_topup(session, user_id, payment)
        if sale_mode != "subscription":
            raise ValueError("Unknown payment product")
        months = payment.subscription_duration_months
        device_limit = payment.hwid_device_limit
        await lte_dal.lock_account(session, user_id)

        db_user = await user_dal.get_user_by_id(session, user_id)
        if not db_user:
            logging.error(
                f"User {user_id} not found in DB for paid subscription activation."
            )
            return None

        panel_user_uuid, panel_sub_link_id, panel_short_uuid, panel_user_created_now = (
            await self._get_or_create_panel_user_link_details(session, user_id, db_user)
        )

        if not panel_user_uuid or not panel_sub_link_id:
            logging.error(
                f"Failed to ensure panel user for TG {user_id} during paid subscription."
            )
            return None

        try:
            months_int = int(months)
        except Exception:
            months_int = 1

        current_active_sub = await subscription_dal.get_active_subscription_by_user_id(
            session, user_id, panel_user_uuid
        )
        if current_active_sub and current_active_sub.end_date:
            current_active_sub.end_date = as_utc(current_active_sub.end_date)
        now_utc = datetime.now(timezone.utc)

        # Historical invoices may have no recorded tier. New invoices always
        # include it; old invoices retain their existing activation behavior.
        effective_device_limit = device_limit
        if effective_device_limit is None and settings.device_plans_active:
            effective_device_limit = settings.base_device_limit

        has_remaining = bool(
            current_active_sub
            and current_active_sub.end_date
            and current_active_sub.end_date > now_utc
        )
        purchased_days = (add_months(now_utc, months_int) - now_utc).days

        if has_remaining:
            # Only a *recorded* paid tariff counts as the "old tier". Trial/bonus/
            # legacy subscriptions have no tariff (NULL) -> not a switch, just stack.
            old_tier = current_active_sub.hwid_device_limit
            is_tier_switch = bool(
                settings.device_plans_active
                and effective_device_limit is not None
                and old_tier is not None
                and int(old_tier) != int(effective_device_limit)
            )
            if is_tier_switch:
                # Value-preserving conversion: the remaining days of the old tier
                # are converted by cost into the new tier, then the purchased
                # period is added on top. No surcharge/refund (no balance).
                remaining_days = max(0, (current_active_sub.end_date - now_utc).days)
                rate_old = settings.tier_monthly_rate(int(old_tier))
                rate_new = settings.tier_monthly_rate(int(effective_device_limit))
                if rate_old and rate_new:
                    converted_days = int(round(remaining_days * rate_old / rate_new))
                else:
                    converted_days = remaining_days
                start_date = now_utc
                duration_days_total = converted_days + purchased_days
                logging.info(
                    "Tier switch for user %s: %s->%s devices, remaining %sd -> "
                    "converted %sd + %sd purchased",
                    user_id, old_tier, effective_device_limit,
                    remaining_days, converted_days, purchased_days,
                )
            else:
                # Same tier (or legacy mode): stack time on top of remaining.
                start_date = current_active_sub.end_date
                duration_days_total = (add_months(start_date, months_int) - start_date).days
        else:
            start_date = now_utc
            duration_days_total = purchased_days
        applied_promo_bonus_days = 0

        if promo_code_id_from_payment and not payment.discount_applied:
            promo_model = await promo_code_dal.get_promo_code_by_id(
                session, promo_code_id_from_payment
            )
            if (
                promo_model
                and promo_model.is_active
                and promo_model.current_activations < promo_model.max_activations
            ):
                applied_promo_bonus_days = promo_model.bonus_days or 0
                duration_days_total += applied_promo_bonus_days

                activation = await promo_code_dal.record_promo_activation(
                    session,
                    promo_code_id_from_payment,
                    user_id,
                    payment_id=payment_db_id,
                )
                if activation:
                    await promo_code_dal.increment_promo_code_usage(
                        session, promo_code_id_from_payment, allow_overflow=True
                    )
                else:
                    logging.warning(
                        f"Promo code {promo_code_id_from_payment} was already activated by user {user_id}, but bonus applied via payment {payment_db_id}."
                    )
            else:
                logging.warning(
                    f"Promo code ID {promo_code_id_from_payment} (from payment) not found or invalid."
                )
                promo_code_id_from_payment = None

        referral = await get_payment_referral(session, settings, db_user, months_int, payment_db_id)
        referee_days = referral.referee_days if referral else 0
        base_end_date = start_date + timedelta(days=duration_days_total)
        final_end_date = base_end_date + timedelta(days=referee_days)
        await subscription_dal.deactivate_other_active_subscriptions(
            session, panel_user_uuid, panel_sub_link_id
        )

        auto_renew_should_enable = False
        if provider == "yookassa" and settings.yookassa_autopayments_active:
            auto_renew_should_enable = await user_billing_dal.user_has_saved_payment_method(
                session, user_id
            )

        sub_payload = {
            "user_id": user_id,
            "panel_user_uuid": panel_user_uuid,
            "panel_subscription_uuid": panel_sub_link_id,
            "start_date": start_date,
            "end_date": final_end_date,
            "duration_months": months_int,
            "is_active": True,
            "status_from_panel": "ACTIVE",
            "traffic_limit_bytes": settings.user_traffic_limit_bytes,
            "provider": provider,
            "skip_notifications": False,
            "auto_renew_enabled": auto_renew_should_enable,
            "hwid_device_limit": effective_device_limit,
        }
        if referee_days:
            # Keep the notification state of a day extension on the single paid update.
            sub_payload.update(last_notification_sent=None, status_from_panel="ACTIVE_EXTENDED_BY_BOT")
        try:
            new_or_updated_sub = await subscription_dal.upsert_subscription(
                session, sub_payload
            )
        except Exception as e_upsert_sub:
            logging.error(
                f"Failed to upsert paid subscription for user {user_id}: {e_upsert_sub}",
                exc_info=True,
            )
            return None

        panel_update_payload = self._build_panel_update_payload(
            panel_user_uuid=panel_user_uuid,
            expire_at=final_end_date,
            status="DISABLED" if referee_days and db_user.is_banned else "ACTIVE",
            traffic_limit_bytes=settings.user_traffic_limit_bytes,
            hwid_device_limit=effective_device_limit,
        )

        if payment.lte_traffic_bytes is not None:
            await lte_dal.credit(session, user_id, payment.lte_traffic_bytes,
                                 f"payment:{payment_db_id}", payment_db_id)
        from .lte_service import LteService
        panel_update_payload = await LteService(settings, self.panel_service).project_payload(
            session, user_id, panel_user_uuid, panel_update_payload)

        updated_panel_user = await self.panel_service.update_user_details_on_panel(
            panel_user_uuid, panel_update_payload
        )
        if not updated_panel_user or updated_panel_user.get("error"):
            logging.warning(
                f"Panel user details update FAILED for paid sub user {panel_user_uuid}. Response: {updated_panel_user}"
            )
            return None

        if referee_days:
            logging.info(
                "Payment %s: panel expiry for user %s set to %s (%s plus %s referral days).",
                payment_db_id, user_id, final_end_date, base_end_date, referee_days,
            )
        final_subscription_url = updated_panel_user.get("subscriptionUrl")
        final_panel_short_uuid = updated_panel_user.get("shortUuid", panel_short_uuid)

        # Consume discount promo code if payment had one
        try:
            promo_code_service = getattr(self, "promo_code_service", None)
            if not promo_code_service:
                from .promo_code_service import PromoCodeService

                promo_code_service = PromoCodeService(
                    settings, self, self.bot, self.i18n
                )
            await promo_code_service.consume_discount(session, user_id, payment_db_id)
        except Exception as e:
            logging.error(
                f"Failed to consume discount for user {user_id}, payment {payment_db_id}: {e}"
            )
            # Don't fail the subscription activation if discount consumption fails

        return {
            "subscription_id": new_or_updated_sub.subscription_id,
            "end_date": final_end_date,
            "base_end_date": base_end_date,
            "referral": referral,
            "is_active": True,
            "panel_user_uuid": panel_user_uuid,
            "panel_short_uuid": final_panel_short_uuid,
            "subscription_url": final_subscription_url,
            "applied_promo_bonus_days": applied_promo_bonus_days,
            "device_limit": effective_device_limit,
        }

    async def extend_active_subscription_days(
        self,
        session: AsyncSession,
        user_id: int,
        bonus_days: int,
        reason: str = "bonus",
    ) -> Optional[datetime]:
        reason_lower = (reason or "").lower()
        apply_main_traffic_limit = any(
            keyword in reason_lower for keyword in ("admin", "promo code", "referral", "bonus")
        )

        user = await user_dal.get_user_by_id(session, user_id)
        if not user:
            logging.warning(
                f"Cannot extend subscription for user {user_id}: user not found."
            )
            return None

        settings = self.settings
        await lte_dal.lock_account(session, user_id, create=True)

        panel_uuid, panel_sub_uuid, _, _ = await self._get_or_create_panel_user_link_details(
            session, user_id, user
        )
        if not panel_uuid or not panel_sub_uuid:
            logging.error(
                f"Failed to ensure panel user for subscription extension of user {user_id}."
            )
            return None

        active_sub = await subscription_dal.get_active_subscription_by_user_id(
            session, user_id, panel_uuid
        )
        bonus_device_limit = None
        if not active_sub or not active_sub.end_date:
            logging.info(
                f"No active subscription found for user {user_id}. Creating new one for {bonus_days} days."
            )
            start_date = datetime.now(timezone.utc)
            new_end_date_obj = start_date + timedelta(days=bonus_days)

            # Apply main traffic limit for admin/referral/promo bonuses, fallback to trial limit otherwise
            traffic_limit = (
                settings.user_traffic_limit_bytes
                if apply_main_traffic_limit
                else 0
            )

            bonus_device_limit = settings.base_device_limit
            bonus_sub_payload = {
                "user_id": user_id,
                "panel_user_uuid": panel_uuid,
                "panel_subscription_uuid": panel_sub_uuid,
                "start_date": start_date,
                "end_date": new_end_date_obj,
                "duration_months": 0,
                "is_active": True,
                "status_from_panel": "ACTIVE_BONUS",
                "traffic_limit_bytes": traffic_limit,
                "auto_renew_enabled": False,
                "hwid_device_limit": bonus_device_limit,
            }
            await subscription_dal.deactivate_other_active_subscriptions(
                session, panel_uuid, panel_sub_uuid
            )
            updated_sub_model = await subscription_dal.upsert_subscription(
                session, bonus_sub_payload
            )
        else:
            current_end_date = as_utc(active_sub.end_date)
            now_utc = datetime.now(timezone.utc)
            start_point_for_bonus = (
                current_end_date if current_end_date > now_utc else now_utc
            )
            new_end_date_obj = start_point_for_bonus + timedelta(days=bonus_days)

            updated_sub_model = await subscription_dal.update_subscription_end_date(
                session, active_sub.subscription_id, new_end_date_obj
            )

            if (
                apply_main_traffic_limit
                and updated_sub_model
                and updated_sub_model.traffic_limit_bytes != settings.user_traffic_limit_bytes
            ):
                updated_sub_model = await subscription_dal.update_subscription(
                    session,
                    updated_sub_model.subscription_id,
                    {"traffic_limit_bytes": settings.user_traffic_limit_bytes},
                )

        if updated_sub_model:
            # Prepare panel update payload
            panel_update_payload = self._build_panel_update_payload(
                expire_at=new_end_date_obj,
                status="DISABLED" if user.is_banned else "ACTIVE",
                traffic_limit_bytes=(
                    settings.user_traffic_limit_bytes if apply_main_traffic_limit else None
                ),
                hwid_device_limit=bonus_device_limit,
                include_uuid=False,
            )

            from .lte_service import LteService
            panel_update_payload = await LteService(settings, self.panel_service).project_payload(
                session, user_id, panel_uuid, panel_update_payload)

            panel_update_success = (
                await self.panel_service.update_user_details_on_panel(
                    panel_uuid,
                    panel_update_payload,
                )
            )
            if not panel_update_success:
                logging.warning(
                    f"Panel expiry update failed for {panel_uuid} after {reason} bonus. Local DB was updated to {new_end_date_obj}."
                )

            logging.info(
                f"Subscription for user {user_id} extended by {bonus_days} days ({reason}). New end date: {new_end_date_obj}."
            )
            return new_end_date_obj
        else:
            logging.error(
                f"Failed to update subscription end date locally for user {user_id}."
            )
            return None

    async def get_active_subscription_details(
        self, session: AsyncSession, user_id: int
    ) -> Optional[Dict[str, Any]]:
        db_user = await user_dal.get_user_by_id(session, user_id)
        if not db_user or not db_user.panel_user_uuid:
            logging.info(
                f"User {user_id} not found in DB or no panel_user_uuid for 'my_subscription'."
            )
            return None

        panel_user_uuid = db_user.panel_user_uuid
        local_active_sub = await subscription_dal.get_active_subscription_by_user_id(
            session, user_id, panel_user_uuid
        )
        panel_user_data = await self.panel_service.get_user_by_ref(panel_user_uuid)

        if not panel_user_data:
            logging.warning(
                f"Panel user {panel_user_uuid} not found on panel for user {user_id}. Clearing local linkage."
            )
            await subscription_dal.deactivate_all_user_subscriptions(session, user_id)
            await user_dal.update_user(session, user_id, {"panel_user_uuid": None})
            return None

        if local_active_sub:
            update_payload_local = {}
            panel_status = panel_user_data.get("status", "UNKNOWN").upper()
            panel_expire_at_str = panel_user_data.get("expireAt")
            traffic_stats = panel_user_data.get("userTraffic") or {}
            panel_traffic_used = traffic_stats.get("usedTrafficBytes")
            panel_traffic_limit = panel_user_data.get("trafficLimitBytes")
            panel_sub_uuid_from_panel = panel_user_data.get(
                "subscriptionUuid"
            ) or panel_user_data.get("shortUuid")

            if local_active_sub.status_from_panel != panel_status:
                update_payload_local["status_from_panel"] = panel_status
            if panel_expire_at_str:
                panel_expire_dt = datetime.fromisoformat(
                    panel_expire_at_str.replace("Z", "+00:00")
                )
                if local_active_sub.end_date.replace(
                    microsecond=0
                ) != panel_expire_dt.replace(microsecond=0):
                    update_payload_local["end_date"] = panel_expire_dt
                    update_payload_local["last_notification_sent"] = None
            if (
                panel_traffic_used is not None
                and local_active_sub.traffic_used_bytes != panel_traffic_used
            ):
                update_payload_local["traffic_used_bytes"] = panel_traffic_used
            if (
                panel_traffic_limit is not None
                and local_active_sub.traffic_limit_bytes != panel_traffic_limit
            ):
                update_payload_local["traffic_limit_bytes"] = panel_traffic_limit
            if (
                panel_sub_uuid_from_panel
                and local_active_sub.panel_subscription_uuid
                != panel_sub_uuid_from_panel
            ):
                update_payload_local["panel_subscription_uuid"] = (
                    panel_sub_uuid_from_panel
                )

            is_active_based_on_panel = panel_status == "ACTIVE" and (
                panel_expire_dt > datetime.now(timezone.utc)
                if panel_expire_dt
                else False
            )
            if local_active_sub.is_active != is_active_based_on_panel:
                update_payload_local["is_active"] = is_active_based_on_panel

            if update_payload_local:
                await subscription_dal.update_subscription(
                    session, local_active_sub.subscription_id, update_payload_local
                )

        panel_end_date = (
            datetime.fromisoformat(panel_user_data["expireAt"].replace("Z", "+00:00"))
            if panel_user_data.get("expireAt")
            else None
        )
        config_link_raw = panel_user_data.get("subscriptionUrl")
        display_link, connect_button_url = await prepare_config_links(self.settings, config_link_raw)
        hwid_limit = panel_user_data.get("hwidDeviceLimit")
        if hwid_limit is None:
            hwid_limit = self.settings.USER_HWID_DEVICE_LIMIT

        return {
            "user_id": extract_panel_user_ref(panel_user_data),
            "end_date": panel_end_date,
            "status_from_panel": panel_user_data.get("status", "UNKNOWN").upper(),
            "config_link": display_link,
            "connect_button_url": connect_button_url,
            "traffic_limit_bytes": panel_user_data.get("trafficLimitBytes"),
            "traffic_used_bytes": (panel_user_data.get("userTraffic") or {}).get("usedTrafficBytes"),
            "user_bot_username": db_user.username,
            "is_panel_data": True,
            "max_devices": hwid_limit,
        }

    async def get_subscriptions_ending_soon(
        self, session: AsyncSession, days_threshold: int
    ) -> List[Dict[str, Any]]:
        subs_models_with_users = (
            await subscription_dal.get_subscriptions_near_expiration(
                session, days_threshold
            )
        )
        results = []
        for sub_model in subs_models_with_users:
            if (
                sub_model.user
                and sub_model.end_date
                and not sub_model.skip_notifications
            ):
                days_left = (
                    sub_model.end_date - datetime.now(timezone.utc)
                ).total_seconds() / (24 * 3600)
                results.append(
                    {
                        "user_id": sub_model.user_id,
                        "first_name": sub_model.user.first_name
                        or f"User {sub_model.user_id}",
                        "language_code": sub_model.user.language_code
                        or self.settings.DEFAULT_LANGUAGE,
                        "end_date_str": sub_model.end_date.strftime("%d.%m.%Y"),
                        "days_left": max(0, int(round(days_left))),
                        "subscription_end_date_iso_for_update": sub_model.end_date,
                    }
                )
        return results

    async def charge_subscription_renewal(
        self,
        session: AsyncSession,
        sub: Subscription,
    ) -> bool:
        """Attempt to charge user using saved payment method. Return True on initiated/handled, False on failure."""
        settings = self.settings
        if not sub.auto_renew_enabled:
            return True
        # If autopayments are disabled globally, skip charging attempts
        if not settings.yookassa_autopayments_active:
            return True
        if sub.provider != "yookassa":
            logging.info("Auto-renew skipped: provider %s does not support auto-renew", sub.provider)
            return True

        from db.dal.user_billing_dal import get_user_default_payment_method
        default_pm = await get_user_default_payment_method(session, sub.user_id)
        if not default_pm:
            logging.info(f"Auto-renew skipped: no saved payment method for user {sub.user_id}")
            return False

        try:
            from .yookassa_service import YooKassaService  # local import to avoid cycles
            yk: YooKassaService = self.yookassa_service  # type: ignore[attr-defined]
        except Exception:
            yk = None  # type: ignore
        if not yk or not getattr(yk, 'configured', False):
            logging.warning("YooKassa unavailable for auto-renew")
            return False

        months = sub.duration_months or 1
        renew_device_limit = sub.hwid_device_limit if sub.hwid_device_limit is not None else settings.base_device_limit
        amount = (settings.get_plan_price(int(renew_device_limit), int(months))
                  if renew_device_limit is not None else None)
        if not amount:
            logging.error(
                f"Auto-renew price missing for {months} months / {renew_device_limit} devices"
            )
            return False

        payment_description = f"Auto-renewal for {months} months"
        payment_record = await payment_dal.create_payment_record(
            session,
            {
                "user_id": sub.user_id,
                "product_type": "subscription",
                "purchase_value": months,
                "amount": float(amount),
                "currency": "RUB",
                "status": "pending_yookassa",
                "description": payment_description,
                "subscription_duration_months": int(months),
                "provider": "yookassa",
                "hwid_device_limit": renew_device_limit,
            },
            settings=self.settings,
        )

        metadata = {
            "user_id": str(sub.user_id),
            "auto_renew_for_subscription_id": str(sub.subscription_id),
            "subscription_months": str(months),
            "payment_db_id": str(payment_record.payment_id),
        }
        if renew_device_limit is not None:
            metadata["device_limit"] = str(renew_device_limit)
        resp = await yk.create_payment(
            amount=float(amount),
            currency="RUB",
            description=payment_description,
            metadata=metadata,
            payment_method_id=default_pm.provider_payment_method_id,
            save_payment_method=False,
            capture=True,
        )
        if not resp or resp.get("status") not in {"pending", "waiting_for_capture", "succeeded"}:
            logging.error(f"Auto-renew create_payment failed: {resp}")
            return False
        provider_payment_id = resp.get("id")
        if provider_payment_id:
            await payment_dal.update_provider_payment_and_status(
                session,
                payment_db_id=payment_record.payment_id,
                provider_payment_id=provider_payment_id,
                new_status="pending_yookassa",
            )
        logging.info(f"Auto-renew initiated for user {sub.user_id} payment_id={resp.get('id')}")
        return True

    async def update_last_notification_sent(
        self, session: AsyncSession, user_id: int, subscription_end_date: datetime
    ):
        sub_to_update = (
            await subscription_dal.find_subscription_for_notification_update(
                session, user_id, subscription_end_date
            )
        )
        if sub_to_update:
            await subscription_dal.update_subscription_notification_time(
                session, sub_to_update.subscription_id, datetime.now(timezone.utc)
            )
            logging.info(
                f"Updated last_notification_sent for user {user_id}, sub_id {sub_to_update.subscription_id}"
            )
        else:
            logging.warning(
                f"Could not find subscription for user {user_id} ending at {subscription_end_date.isoformat()} to update notification time."
            )

    # Helpers
    def _build_panel_update_payload(
        self,
        *,
        panel_user_uuid: Optional[str] = None,
        expire_at: Optional[datetime] = None,
        status: Optional[str] = None,
        traffic_limit_bytes: Optional[int] = None,
        include_uuid: bool = True,
        traffic_limit_strategy: Optional[str] = None,
        hwid_device_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        # The user identity is injected by PanelApiService.update_user_details_on_panel
        # as the numeric `id` the 3.x PATCH /api/users body expects; panel_user_uuid /
        # include_uuid are kept only so existing call sites stay valid.
        if expire_at is not None:
            payload["expireAt"] = expire_at.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        if status is not None:
            payload["status"] = status
        if traffic_limit_bytes is not None:
            payload["trafficLimitBytes"] = traffic_limit_bytes
            payload["trafficLimitStrategy"] = "NO_RESET"
        if hwid_device_limit is not None:
            try:
                hwid_int = int(hwid_device_limit)
                if hwid_int >= 0:
                    payload["hwidDeviceLimit"] = hwid_int
            except (TypeError, ValueError):
                pass
        if self.settings.parsed_user_external_squad_uuid:
            payload["externalSquadUuid"] = self.settings.parsed_user_external_squad_uuid
        return payload

    def _resolve_subscription_tier(self, sub: Optional[Subscription]) -> Optional[int]:
        if sub is None:
            return None
        return sub.hwid_device_limit if sub.hwid_device_limit is not None else self.settings.base_device_limit

    async def compute_switch_preview(
        self, session: AsyncSession, user_id: int, target_devices: int, months: int
    ) -> Dict[str, Any]:
        """Preview the effect of buying (target_devices, months) for the user.

        Mirrors the value-preserving conversion done in activate_subscription so
        the bot can warn the user before payment. No panel calls, local data only.

        direction: 'new' (no active sub) | 'same' (same tier, time stacks) |
                   'upgrade' / 'downgrade' (tier change, days recalculated).
        """
        settings = self.settings
        now = datetime.now(timezone.utc)
        active = await subscription_dal.get_active_subscription_by_user_id(session, user_id)
        if active and active.end_date:
            active.end_date = as_utc(active.end_date)
        purchased_days = (add_months(now, int(months)) - now).days

        if not active or not active.end_date or active.end_date <= now:
            return {
                "has_active": False,
                "current_devices": None,
                "remaining_days": 0,
                "converted_days": 0,
                "purchased_days": purchased_days,
                "total_days": purchased_days,
                "projected_end_date": now + timedelta(days=purchased_days),
                "direction": "new",
            }

        # Only a recorded paid tariff counts; trial/bonus/legacy (NULL) -> treat
        # the purchase as a plain renewal (stack), not a tier switch.
        old_tier = active.hwid_device_limit
        remaining_days = max(0, (active.end_date - now).days)

        if (
            not settings.device_plans_active
            or old_tier is None
            or int(old_tier) == int(target_devices)
        ):
            total = remaining_days + purchased_days
            return {
                "has_active": True,
                "current_devices": old_tier,
                "remaining_days": remaining_days,
                "converted_days": remaining_days,
                "purchased_days": purchased_days,
                "total_days": total,
                "projected_end_date": now + timedelta(days=total),
                "direction": "same",
            }

        rate_old = settings.tier_monthly_rate(int(old_tier))
        rate_new = settings.tier_monthly_rate(int(target_devices))
        if rate_old and rate_new:
            converted = int(round(remaining_days * rate_old / rate_new))
        else:
            converted = remaining_days
        total = converted + purchased_days
        direction = "upgrade" if (rate_new or 0) > (rate_old or 0) else "downgrade"
        return {
            "has_active": True,
            "current_devices": old_tier,
            "remaining_days": remaining_days,
            "converted_days": converted,
            "purchased_days": purchased_days,
            "total_days": total,
            "projected_end_date": now + timedelta(days=total),
            "direction": direction,
        }

    async def set_subscription_device_limit(
        self, session: AsyncSession, user_id: int, device_limit: int
    ) -> bool:
        """Admin override: set the device tier on the user's active subscription.

        Updates the local record and pushes hwidDeviceLimit to the panel. Does NOT
        touch the end date (no day conversion) — this is a manual grant, not a sale.
        """
        user = await user_dal.get_user_by_id(session, user_id)
        if not user:
            return False
        panel_uuid, _panel_sub_uuid, _short, _created = (
            await self._get_or_create_panel_user_link_details(session, user_id, user)
        )
        if not panel_uuid:
            return False
        active_sub = await subscription_dal.get_active_subscription_by_user_id(
            session, user_id, panel_uuid
        )
        if not active_sub:
            return False
        try:
            await subscription_dal.update_subscription(
                session, active_sub.subscription_id, {"hwid_device_limit": int(device_limit)}
            )
            panel_payload = self._build_panel_update_payload(
                panel_user_uuid=panel_uuid,
                hwid_device_limit=int(device_limit),
            )
            updated = await self.panel_service.update_user_details_on_panel(
                panel_uuid, panel_payload
            )
            await session.commit()
        except Exception as exc:
            await session.rollback()
            logging.error(
                "Failed to set device limit %s for user %s: %s",
                device_limit, user_id, exc, exc_info=True,
            )
            return False
        if isinstance(updated, dict) and updated.get("error"):
            return False
        return bool(updated)

    def is_switch_allowed(self, direction: str) -> bool:
        """Check tariff-switch direction flags. 'same'/'new' are always allowed."""
        if direction == "upgrade":
            return bool(self.settings.TARIFF_SWITCH_UPGRADE_ENABLED)
        if direction == "downgrade":
            return bool(self.settings.TARIFF_SWITCH_DOWNGRADE_ENABLED)
        return True
