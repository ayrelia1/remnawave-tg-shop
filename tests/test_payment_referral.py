from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from bot.services.referral_service import ReferralService
from bot.services.stars_service import StarsService
from bot.services.subscription_service import SubscriptionService
from bot.utils.date_utils import add_months, as_utc
from db.dal import subscription_dal
from db.models import PromoCode, Subscription, User
from tests.conftest import panel_user
from test_lte_service import flow as flow_fixture
from test_lte_service import invoice

flow = flow_fixture


async def test_payment_grants_month_and_referral_day_in_one_update(flow, monkeypatch):
    settings = flow.settings
    settings.device_stars_options[5][1] = 100
    settings.STARS_PROVIDER_TOKEN = ""
    settings.SUBSCRIPTION_MINI_APP_URL = None
    settings.LOG_PAYMENTS = False
    settings.referral_bonus_referee = {1: 1}
    settings.referral_bonus_inviter = {1: 3}
    i18n = SimpleNamespace(gettext=Mock(side_effect=lambda lang, key, **kw: key))
    accounts = {
        "42": panel_user(user_id=42, telegram_id=1, shortUuid="buyer"),
        "43": panel_user(user_id=43, telegram_id=2, shortUuid="inviter"),
    }
    panel = AsyncMock()
    panel.get_users_by_filter.side_effect = lambda telegram_id: [
        user for user in accounts.values() if user["telegramId"] == telegram_id
    ]
    panel.get_user_by_ref.side_effect = accounts.__getitem__

    def update_user(ref, payload):
        accounts[ref].update(payload)
        return accounts[ref]

    panel.update_user_details_on_panel.side_effect = update_user
    subscriptions = SubscriptionService(settings, panel, flow.bot, i18n)
    referral = ReferralService(settings, subscriptions, flow.bot, i18n)
    stars = StarsService(flow.bot, settings, i18n, subscriptions, referral)
    flow.bot.send_invoice = AsyncMock()
    inviter_end = datetime.now(timezone.utc) + timedelta(days=10)
    lookup = AsyncMock(wraps=subscription_dal.get_active_subscription_by_user_id)
    monkeypatch.setattr(subscription_dal, "get_active_subscription_by_user_id", lookup)

    async with flow.factory() as session:
        buyer = await session.get(User, 1)
        session.add(User(user_id=2, first_name="Inviter", panel_user_uuid="43"))
        session.add(Subscription(user_id=2, panel_user_uuid="43", panel_subscription_uuid="inviter",
                                 end_date=inviter_end, is_active=True))
        buyer.referred_by_id = 2
        await session.commit()
        payment_id = await stars.create_invoice(session, 1, 1, 100, "One month", device_limit=5)
        message = SimpleNamespace(from_user=SimpleNamespace(id=1),
                                  successful_payment=SimpleNamespace(provider_payment_charge_id="charge-1"))
        for _ in range(2):
            await stars.process_successful_payment(session, message, payment_id, 1, 100, {"i18n_instance": i18n})
        sub = (await session.scalars(select(Subscription).where(Subscription.user_id == 1))).one()
        paid_end = add_months(as_utc(sub.start_date), 1)
        expected = paid_end + timedelta(days=1)
        assert as_utc(sub.end_date) == expected
        assert sub.duration_months == 1 and sub.hwid_device_limit == 5
        inviter_sub = (await session.scalars(select(Subscription).where(Subscription.user_id == 2))).one()
        assert as_utc(inviter_sub.end_date) == inviter_end + timedelta(days=3)
    assert [call.args[1] for call in lookup.await_args_list] == [1, 2]
    assert [call.args[0] for call in panel.update_user_details_on_panel.await_args_list] == ["42", "43"]
    assert accounts["42"]["expireAt"] == expected.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    receipt, = [c for c in i18n.gettext.call_args_list if c.args[1] == "payment_successful_with_referral_bonus_full"]
    assert receipt.kwargs["base_end_date"] == paid_end.strftime("%Y-%m-%d")
    assert receipt.kwargs["final_end_date"] == expected.strftime("%Y-%m-%d")
    assert receipt.kwargs["bonus_days"] == 1
    assert receipt.kwargs["inviter_name"] == "Inviter"
    assert [call.args[0] for call in flow.bot.send_message.await_args_list] == [2, 1]


@pytest.mark.parametrize(("enabled", "once", "previous_product", "eligible"), [
    (False, False, None, False),
    (True, True, "subscription", False),
    (True, True, "lte_topup", True),
    (True, False, "subscription", True),
])
async def test_referral_eligibility_on_renewal(flow, enabled, once, previous_product, eligible):
    settings = flow.settings
    settings.REFERRAL_ENABLED = enabled
    settings.REFERRAL_ONE_BONUS_PER_REFEREE = once
    settings.referral_bonus_referee = {3: 2}
    settings.referral_bonus_inviter = {3: 7}
    old_end = datetime.now(timezone.utc) + timedelta(days=10)
    async with flow.factory() as session:
        session.add(User(user_id=2))
        (await session.get(User, 1)).referred_by_id = 2
        session.add(Subscription(user_id=1, panel_user_uuid="42", panel_subscription_uuid="short",
                                 end_date=old_end, hwid_device_limit=5, is_active=True))
        if previous_product == "lte_topup":
            await invoice(session, "lte_topup", 25, None)
        elif previous_product == "subscription":
            await invoice(session)
        payment = await invoice(session)
        result = await flow.subscription.activate_subscription(session, 1, 3, 500, payment.payment_id)
        base_end = add_months(old_end, 3)
        assert result["base_end_date"] == base_end
        assert result["end_date"] == base_end + timedelta(days=2 if eligible else 0)
        if eligible:
            assert result["referral"].inviter_days == 7
        else:
            assert result["referral"] is None


@pytest.mark.parametrize("buyer_days, inviter_days", [(2, 0), (0, 7)])
async def test_independent_rewards_stack_with_tariff_switch_and_promo(flow, buyer_days, inviter_days):
    settings = flow.settings
    settings.referral_bonus_referee = {3: buyer_days}
    settings.referral_bonus_inviter = {3: inviter_days}
    old_end = datetime.now(timezone.utc) + timedelta(days=10, hours=1)
    async with flow.factory() as session:
        session.add(User(user_id=2))
        buyer = await session.get(User, 1)
        buyer.referred_by_id = 2
        buyer.is_banned = bool(buyer_days)
        session.add(Subscription(user_id=1, panel_user_uuid="42", panel_subscription_uuid="short",
                                 end_date=old_end, hwid_device_limit=2, is_active=True))
        promo = PromoCode(code="promo", bonus_days=4, max_activations=3, created_by_admin_id=2)
        session.add(promo)
        payment = await invoice(session, devices=5)
        payment.promo_code_id = promo.promo_code_id
        result = await flow.subscription.activate_subscription(
            session, 1, 3, 500, payment.payment_id, promo_code_id_from_payment=promo.promo_code_id,
        )
        sub = (await session.scalars(select(Subscription).where(Subscription.user_id == 1))).one()
        # Ten full remaining days at the old price convert to six at the new price.
        base_end = add_months(as_utc(sub.start_date), 3) + timedelta(days=6 + 4)
        assert result["base_end_date"] == base_end
        assert as_utc(sub.end_date) == base_end + timedelta(days=buyer_days)
        assert result["referral"].inviter_days == inviter_days
        assert result["applied_promo_bonus_days"] == 4
        assert flow.panel.user["status"] == ("DISABLED" if buyer.is_banned else "ACTIVE")
        assert len(flow.panel.updates) == 1
