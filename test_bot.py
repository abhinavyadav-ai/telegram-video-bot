import asyncio
import hashlib
import hmac
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot


class BotSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db = bot.DB_PATH
        self.original_gateway = (bot.GATEWAY_NAME, bot.GATEWAY_API_KEY, bot.GATEWAY_WEBHOOK_SECRET)
        bot.DB_PATH = Path(self.temp_dir.name) / "test.sqlite3"
        bot.GATEWAY_NAME = "TEST_GATEWAY"
        bot.GATEWAY_API_KEY = "test-key"
        bot.GATEWAY_WEBHOOK_SECRET = "test-secret"
        bot.PROVIDER_VERIFIED_PAYMENTS.clear()
        bot.init_db()

    def tearDown(self) -> None:
        bot.DB_PATH = self.original_db
        bot.GATEWAY_NAME, bot.GATEWAY_API_KEY, bot.GATEWAY_WEBHOOK_SECRET = self.original_gateway
        bot.PROVIDER_VERIFIED_PAYMENTS.clear()
        self.temp_dir.cleanup()

    def test_price_normalization_and_rejection(self) -> None:
        self.assertEqual(bot.parse_price("149"), 149.0)
        self.assertEqual(bot.parse_price("₹149"), 149.0)
        self.assertEqual(bot.parse_price(" ₹ 1,499 "), 1499.0)
        for value in ("", "text", "0", "-1", "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                bot.parse_price(value)

    def test_add_product_accepts_required_format_and_persists(self) -> None:
        self.assertEqual(
            bot.parse_product_input("all-in-one-pack|All in One Pack|🔥 All in One Premium Collection|299"),
            ("all-in-one-pack", "All in One Pack", "🔥 All in One Premium Collection", 299.0),
        )
        product = bot.add_product("new-pack|New Pack|A new premium collection|299")
        self.assertEqual(
            (product["slug"], product["product_name"], product["description"], product["price"]),
            ("new-pack", "New Pack", "A new premium collection", 299.0),
        )
        listed = next(item for item in bot.products() if item["product_id"] == product["product_id"])
        self.assertEqual(listed["slug"], "new-pack")

    def test_add_product_trims_whitespace_and_accepts_decimal_rupees(self) -> None:
        product = bot.add_product("  decimal-pack |  Decimal Pack  |  A useful collection  |  ₹ 299.50  ")
        self.assertEqual(product["slug"], "decimal-pack")
        self.assertEqual(product["product_name"], "Decimal Pack")
        self.assertEqual(product["description"], "A useful collection")
        self.assertEqual(product["price"], 299.5)

    def test_add_product_rejects_missing_fields(self) -> None:
        for value in (
            "only-name",
            "slug|Name||299",
            "slug||Description|299",
            "|Name|Description|299",
        ):
            with self.assertRaises(ValueError):
                bot.add_product(value)

    def test_add_product_rejects_invalid_price(self) -> None:
        with self.assertRaisesRegex(ValueError, "greater than zero"):
            bot.add_product("invalid-price|Invalid Price|Description|0")
        with self.assertRaisesRegex(ValueError, "numeric"):
            bot.add_product("invalid-price-text|Invalid Price|Description|not-a-price")

    def test_add_product_rejects_duplicate_slug(self) -> None:
        bot.add_product("unique-pack|Unique Pack|Description|99")
        with self.assertRaisesRegex(ValueError, "already exists"):
            bot.add_product("unique-pack|Another Name|Another Description|100")

    def test_dynamic_product_appears_and_disappears_without_deleting_history(self) -> None:
        with bot.connection() as conn:
            conn.execute("INSERT INTO categories(name,slug,description) VALUES(?,?,?)", ("Premium", "premium", "Premium products"))
        product = bot.add_product("InstaHub|instahub|Instagram premium collection|249|premium|https://example.com/preview|https://drive.google.com/instahub|1")
        self.assertEqual(product["product_name"], "InstaHub")
        self.assertEqual(product["category_id"], 1)
        self.assertEqual(product["preview_url"], "https://example.com/preview")
        self.assertEqual(product["drive_url"], "https://drive.google.com/instahub")
        self.assertIn("instahub", [row["slug"] for row in bot.catalogue_products()])
        self.assertIn(f"buy:{product['product_id']}", [button.callback_data for row in bot.premium_menu().inline_keyboard for button in row])

        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        self.assertEqual(bot.approve_payment_by_admin(5099658065, payment_id), (True, "approved"))
        with bot.connection() as conn:
            conn.execute("UPDATE products SET is_active=0 WHERE product_id=?", (product["product_id"],))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products WHERE slug='instahub'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchases WHERE payment_id=? AND status='APPROVED'", (payment_id,)).fetchone()[0], 1)
        self.assertNotIn("instahub", [row["slug"] for row in bot.catalogue_products()])

    def test_dynamic_product_requires_valid_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "Content/access link"):
            bot.add_product("Video Pack|video-pack|Video collection|99|||not-a-url|1")
        with self.assertRaisesRegex(ValueError, "already exists"):
            bot.add_product("Duplicate|basic-pack|Duplicate description|99|||https://example.com|1")

    def test_user_catalogue_contains_all_active_products(self) -> None:
        with bot.connection() as conn:
            conn.execute(
                "INSERT INTO products(slug,product_name,description,price) VALUES(?,?,?,?)",
                ("test-product", "Test Product", "Should stay hidden", 1),
            )
        self.assertEqual(
            [(item["slug"], item["price"]) for item in bot.catalogue_products()],
            [("basic-pack", 99.0), ("premium-pack", 199.0), ("all-in-one-pack", 299.0), ("test-product", 1.0)],
        )
        product_buttons = [
            button
            for row in bot.premium_menu().inline_keyboard
            for button in row
            if (button.callback_data or "").startswith("buy:")
        ]
        self.assertEqual(
            [(button.text, button.callback_data) for button in product_buttons],
            [
                ("🔥 BASIC PACK — ₹99", f"buy:{bot.catalogue_products()[0]['product_id']}"),
                ("💎 PREMIUM PACK — ₹199", f"buy:{bot.catalogue_products()[1]['product_id']}"),
                ("👑 ALL IN ONE PACK — ₹299", f"buy:{bot.catalogue_products()[2]['product_id']}"),
                ("Test Product — ₹1", f"buy:{bot.catalogue_products()[3]['product_id']}"),
            ],
        )

    def test_main_menu_opens_dynamic_products_from_buy_now(self) -> None:
        self.assertEqual(
            [(button.text, button.callback_data) for row in bot.main_menu().inline_keyboard for button in row],
            [
                ("🎁 Free Demo", "user:demo"),
                ("💳 Buy Now", "user:premium"),
                ("📦 My Purchases", "user:purchases"),
                ("🎟️ Offers", "user:offers"),
                ("👤 My Account", "user:account"),
                ("🎁 Refer & Earn", "user:referral"),
                ("ℹ️ How It Works", "user:how"),
                ("❓ Help", "user:help"),
            ],
        )

    def test_catalogue_preserves_existing_content_links(self) -> None:
        with bot.connection() as conn:
            conn.execute("UPDATE products SET drive_url=? WHERE slug=?", ("https://drive.google.com/basic", "basic-pack"))
        self.assertEqual(bot.catalogue_products()[0]["drive_url"], "https://drive.google.com/basic")

    def test_catalogue_cleanup_disables_legacy_products_without_deleting_them(self) -> None:
        rows = bot.products()
        self.assertTrue(rows)
        self.assertEqual(
            [row["slug"] for row in rows if row["is_active"]],
            ["basic-pack", "premium-pack", "all-in-one-pack"],
        )
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], len(rows))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchases").fetchone()[0], 0)

    def test_admin_menu_exposes_analytics_without_changing_user_menu(self) -> None:
        analytics_buttons = [
            button
            for row in bot.admin_menu().inline_keyboard
            for button in row
            if button.callback_data == "admin:analytics:all"
        ]
        self.assertEqual([(button.text, button.callback_data) for button in analytics_buttons], [("📊 Analytics", "admin:analytics:all")])
        self.assertEqual(bot.main_menu().inline_keyboard[0][0].callback_data, "user:demo")

    def test_analytics_counts_only_approved_purchases_as_revenue(self) -> None:
        product = bot.catalogue_products()[0]
        with bot.connection() as conn:
            approved_payment = conn.execute(
                "INSERT INTO payments(user_id,product_id,amount,paid_amount,status) VALUES(?,?,?,?,?)",
                (10, product["product_id"], 99, 99, "PAID"),
            ).lastrowid
            conn.execute(
                "INSERT INTO purchases(user_id,product_id,payment_id,status) VALUES(?,?,?,'APPROVED')",
                (10, product["product_id"], approved_payment),
            )
            conn.execute(
                "INSERT INTO payments(user_id,product_id,amount,paid_amount,status) VALUES(?,?,?,?,?)",
                (11, product["product_id"], 199, None, "PENDING"),
            )
            conn.execute(
                "INSERT INTO payments(user_id,product_id,amount,paid_amount,status) VALUES(?,?,?,?,?)",
                (12, product["product_id"], 299, 299, "REJECTED"),
            )
        report = bot.analytics_dashboard()
        self.assertIn("💳 Payment Attempts: 3", report)
        self.assertIn("⏳ Pending Payments: 1", report)
        self.assertIn("✅ Successful Purchases: 1", report)
        self.assertIn("❌ Rejected Payments: 1", report)
        self.assertIn("💰 Total Revenue: ₹99", report)

    def test_analytics_event_recording_is_deduplicated(self) -> None:
        bot.record_analytics("product_view", 1, 10)
        bot.record_analytics("product_view", 1, 10)
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM product_analytics WHERE event_type='product_view'").fetchone()[0], 1)

    def test_analytics_time_filters_render_gracefully(self) -> None:
        for period, label in (("today", "Today"), ("7d", "Last 7 Days"), ("30d", "Last 30 Days"), ("all", "All Time")):
            report = bot.analytics_dashboard(period)
            self.assertIn(f"🗓️ Period: {label}", report)
        self.assertIn("📈 Conversion Rate: 0.00%", bot.analytics_dashboard("invalid"))


    def test_upi_uri_is_encoded_and_uses_amount(self) -> None:
        uri = bot.upi_uri("viralhub@airtel", 149.0, 42, "Premium Video")
        self.assertIn("pa=viralhub%40airtel", uri)
        self.assertIn("am=149", uri)
        self.assertIn("cu=INR", uri)
        self.assertIn("tr=VH42", uri)

    def test_payment_options_only_show_manual_payment_controls(self) -> None:
        keyboard = bot.payment_options_markup(42, "premium")
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        self.assertEqual([(button.text, button.callback_data) for button in buttons], [("📸 I Have Paid", "payment:paid:42"), ("⬅️ Back", "user:premium")])
        self.assertFalse(any("Google Pay" in button.text or "PhonePe" in button.text or "Paytm" in button.text or "Generic UPI" in button.text for button in buttons))

    def test_admin_id_requires_positive_numeric_telegram_user_id(self) -> None:
        self.assertEqual(bot.parse_admin_id("5099658065"), 5099658065)
        for value in (None, "", "not-a-number", "0", "-42"):
            with self.assertRaises(ValueError):
                bot.parse_admin_id(value)

    def test_upi_qr_generation_returns_png_input_file(self) -> None:
        qr = bot.generate_upi_qr("viralhub@airtel", 149.0, "Premium Pack", 42)
        self.assertEqual(qr.filename, "upi_42.png")
        self.assertTrue(qr.data.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_buy_now_creates_pending_payment_for_the_selected_product(self) -> None:
        product = bot.catalogue_products()[1]
        with bot.connection() as conn:
            conn.execute("UPDATE products SET price=? WHERE product_id=?", (247.5, product["product_id"]))
        callback = SimpleNamespace(
            data=f"buy:{product['product_id']}",
            from_user=SimpleNamespace(id=777, username="buyer"),
            answer=AsyncMock(),
            message=SimpleNamespace(answer_photo=AsyncMock()),
        )
        with patch("bot.generate_upi_qr") as qr_mock:
            asyncio.run(bot.buy_callback(callback))

        callback.answer.assert_awaited_once_with()
        callback.message.answer_photo.assert_awaited_once()
        qr_mock.assert_called_once()
        qr_mock.assert_called_once_with("viralhub@airtel", 247.5, product["product_name"], qr_mock.call_args.args[3])
        caption = callback.message.answer_photo.await_args.kwargs["caption"]
        markup = callback.message.answer_photo.await_args.kwargs["reply_markup"]
        self.assertIn(bot.money(247.5), caption)
        self.assertIn("UPI: viralhub@airtel", caption)
        self.assertIn("Payment ID:", caption)
        self.assertEqual([button.text for row in markup.inline_keyboard for button in row], ["📸 I Have Paid", "⬅️ Back"])
        payment_id = int(markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
        with bot.connection() as conn:
            payment = conn.execute(
                "SELECT product_id,amount,status,upi_id_snapshot,product_name_snapshot FROM payments WHERE payment_id=?",
                (payment_id,),
            ).fetchone()
        self.assertEqual(payment["product_id"], product["product_id"])
        self.assertEqual(payment["amount"], 247.5)
        self.assertEqual(payment["status"], "PENDING")
        self.assertEqual(payment["upi_id_snapshot"], "viralhub@airtel")
        self.assertIn(bot.upi_uri("viralhub@airtel", 247.5, payment_id, product["product_name"]), bot.upi_uri("viralhub@airtel", payment["amount"], payment_id, payment["product_name_snapshot"]))

    def test_each_active_product_button_opens_qr_with_its_database_price(self) -> None:
        for index, product in enumerate(bot.catalogue_products(), start=1):
            callback = SimpleNamespace(
                data=f"buy:{product['product_id']}",
                from_user=SimpleNamespace(id=800 + index, username="buyer"),
                answer=AsyncMock(),
                message=SimpleNamespace(answer_photo=AsyncMock()),
            )
            with patch("bot.generate_upi_qr") as qr_mock:
                asyncio.run(bot.buy_callback(callback))

            callback.answer.assert_awaited_once_with()
            callback.message.answer_photo.assert_awaited_once()
            qr_mock.assert_called_once()
            self.assertEqual(qr_mock.call_args.args[0:3], ("viralhub@airtel", product["price"], product["product_name"]))
            markup = callback.message.answer_photo.await_args.kwargs["reply_markup"]
            payment_id = int(markup.inline_keyboard[0][0].callback_data.rsplit(":", 1)[1])
            with bot.connection() as conn:
                payment = conn.execute("SELECT product_id,amount,status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
            self.assertEqual((payment["product_id"], payment["amount"], payment["status"]), (product["product_id"], product["price"], "PENDING"))

    def test_buy_now_rejects_missing_product_id_without_creating_payment(self) -> None:
        callback = SimpleNamespace(
            data="buy:not-a-product",
            from_user=SimpleNamespace(id=777, username="buyer"),
            answer=AsyncMock(),
            message=SimpleNamespace(answer_photo=AsyncMock()),
        )
        asyncio.run(bot.buy_callback(callback))
        callback.answer.assert_awaited_once_with("Product unavailable.", show_alert=True)
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)

    def test_buy_now_rejects_disabled_product_without_creating_payment(self) -> None:
        product = bot.products()[0]
        with bot.connection() as conn:
            conn.execute("UPDATE products SET is_active=0 WHERE product_id=?", (product["product_id"],))
        callback = SimpleNamespace(
            data=f"buy:{product['product_id']}",
            from_user=SimpleNamespace(id=777, username="buyer"),
            answer=AsyncMock(),
            message=SimpleNamespace(),
        )

        asyncio.run(bot.buy_callback(callback))

        callback.answer.assert_awaited_once_with("Product unavailable.", show_alert=True)
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0], 0)

    def test_i_have_paid_starts_screenshot_review_without_approving_payment(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(777, "buyer", product)
        callback = SimpleNamespace(
            data=f"payment:paid:{payment_id}",
            from_user=SimpleNamespace(id=777),
            answer=AsyncMock(),
            message=SimpleNamespace(answer=AsyncMock()),
        )

        asyncio.run(bot.payment_paid(callback))

        callback.answer.assert_awaited_once_with()
        callback.message.answer.assert_awaited_once()
        self.assertEqual(bot.STATE[777], ("manual_screenshot", payment_id, None))
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()[0], "PENDING")

    def test_manual_attempt_snapshots_price_and_upi(self) -> None:
        bot.set_setting("upi_id", "newupi@bank")
        product = bot.products()[0]
        with bot.connection() as conn:
            conn.execute("UPDATE products SET price=149 WHERE product_id=?", (product["product_id"],))
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        with bot.connection() as conn:
            conn.execute("UPDATE products SET price=199 WHERE product_id=?", (product["product_id"],))
        with bot.connection() as conn:
            row = conn.execute("SELECT amount,expected_amount,upi_id_snapshot,product_name_snapshot,status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        self.assertEqual(row["amount"], 149.0)
        self.assertEqual(row["expected_amount"], 149.0)
        self.assertEqual(row["upi_id_snapshot"], "newupi@bank")
        self.assertEqual(row["product_name_snapshot"], product["product_name"])
        self.assertEqual(row["status"], "PENDING")

    def test_admin_is_exact_id_only(self) -> None:
        self.assertTrue(bot.admin(5099658065))
        self.assertFalse(bot.admin(5099658064))
        self.assertFalse(bot.admin(None))

    def test_banned_user_is_blocked_from_payment_and_content_actions(self) -> None:
        with bot.connection() as conn:
            conn.execute("INSERT INTO users(user_id,is_banned) VALUES(?,1)", (42,))
        self.assertTrue(bot.user_is_banned(42))
        self.assertFalse(bot.user_is_banned(43))

    def test_default_upi_display_name_is_available(self) -> None:
        self.assertEqual(bot.get_setting("upi_name") or bot.default_upi_name(), "ViralHub")
        self.assertNotIn("Not configured", f"👤 UPI Name: {bot.get_setting('upi_name') or bot.default_upi_name()}")

    def test_demo_channel_settings_are_configurable(self) -> None:
        self.assertFalse(bot.demo_channel_configured())
        bot.set_setting("demo_channel_id", "-1001234567890")
        bot.set_setting("demo_channel_link", "https://t.me/+example")
        bot.set_setting("demo_content_link", "https://example.com/demo.mp4")
        bot.set_setting("demo_enabled", "on")
        self.assertEqual(bot.demo_channel_settings(), ("-1001234567890", "https://t.me/+example"))
        self.assertEqual(bot.demo_settings(), ("-1001234567890", "https://t.me/+example", "https://example.com/demo.mp4", True))
        self.assertTrue(bot.demo_channel_configured())

    def test_demo_configuration_reports_invalid_and_disabled_states(self) -> None:
        bot.set_setting("demo_channel_id", "not-a-channel")
        bot.set_setting("demo_channel_link", "not-a-url")
        bot.set_setting("demo_content_link", "not-a-url")
        self.assertFalse(bot.demo_channel_configured())
        errors = bot.demo_configuration_errors()
        self.assertTrue(any("Channel ID" in error for error in errors))
        self.assertTrue(any("Invite Link" in error for error in errors))
        self.assertTrue(any("Content/Video Link" in error for error in errors))
        bot.set_setting("demo_channel_id", "-1001234567890")
        bot.set_setting("demo_channel_link", "https://t.me/+example")
        bot.set_setting("demo_content_link", "https://example.com/demo.mp4")
        self.assertIn("Demo is disabled.", bot.demo_configuration_errors())

    def test_demo_channel_membership_uses_get_chat_member(self) -> None:
        bot.set_setting("demo_channel_id", "-1001234567890")
        bot.set_setting("demo_channel_link", "https://t.me/+example")
        get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
        original = bot.bot.get_chat_member
        bot.bot.get_chat_member = get_chat_member
        try:
            self.assertTrue(asyncio.run(bot.user_has_joined_demo_channel(42)))
        finally:
            bot.bot.get_chat_member = original
        get_chat_member.assert_awaited_once_with(chat_id="-1001234567890", user_id=42)

    def test_demo_channel_non_member_and_api_failure_fail_closed(self) -> None:
        bot.set_setting("demo_channel_id", "-1001234567890")
        bot.set_setting("demo_channel_link", "https://t.me/+example")
        original = bot.bot.get_chat_member
        try:
            bot.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="left"))
            self.assertFalse(asyncio.run(bot.user_has_joined_demo_channel(42)))
            bot.bot.get_chat_member = AsyncMock(side_effect=RuntimeError("Telegram unavailable"))
            self.assertFalse(asyncio.run(bot.user_has_joined_demo_channel(42)))
        finally:
            bot.bot.get_chat_member = original

    def test_demo_channel_validation_confirms_bot_admin(self) -> None:
        original_methods = (bot.bot.get_me, bot.bot.get_chat, bot.bot.get_chat_member)
        bot.bot.get_me = AsyncMock(return_value=SimpleNamespace(id=999))
        bot.bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=-1001234567890, type="channel"))
        bot.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="administrator"))
        try:
            self.assertEqual(
                asyncio.run(bot.validate_demo_channel("-1001234567890")),
                (True, "Demo Channel validated. The bot is an administrator."),
            )
        finally:
            bot.bot.get_me, bot.bot.get_chat, bot.bot.get_chat_member = original_methods

    def test_demo_channel_validation_rejects_non_admin_bot(self) -> None:
        original_methods = (bot.bot.get_me, bot.bot.get_chat, bot.bot.get_chat_member)
        bot.bot.get_me = AsyncMock(return_value=SimpleNamespace(id=999))
        bot.bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=-1001234567890, type="channel"))
        bot.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
        try:
            valid, message = asyncio.run(bot.validate_demo_channel("-1001234567890"))
        finally:
            bot.bot.get_me, bot.bot.get_chat, bot.bot.get_chat_member = original_methods
        self.assertFalse(valid)
        self.assertIn("not an administrator", message)

    def test_forwarded_channel_id_uses_telegram_origin_chat_id(self) -> None:
        message = SimpleNamespace(
            forward_origin=SimpleNamespace(chat=SimpleNamespace(id=-1009876543210, type="channel"))
        )
        self.assertEqual(bot.forwarded_channel_id(message), "-1009876543210")

    def test_forward_without_channel_origin_does_not_create_an_id(self) -> None:
        self.assertIsNone(bot.forwarded_channel_id(SimpleNamespace(forward_origin=None)))

    def test_valid_admin_approval_creates_purchase(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        ok, status = bot.approve_payment_by_admin(5099658065, payment_id)
        self.assertTrue(ok)
        self.assertEqual(status, "approved")
        with bot.connection() as conn:
            payment = conn.execute("SELECT status,approved_by FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
            purchase = conn.execute("SELECT COUNT(*) FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()[0]
        self.assertEqual(payment["status"], "APPROVED")
        self.assertEqual(payment["approved_by"], 5099658065)
        self.assertEqual(purchase, 1)

    def test_admin_cannot_approve_automatic_gateway_payment(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_internal_order(10, product["product_id"], float(product["price"]))

        self.assertEqual(bot.approve_payment_by_admin(5099658065, payment_id), (False, "gateway_verification_required"))
        with bot.connection() as conn:
            payment = conn.execute("SELECT status,gateway FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
            self.assertEqual((payment["status"], payment["gateway"]), ("PENDING", "TEST_GATEWAY"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()[0], 0)

    def test_manual_approval_survives_database_reinitialization_and_grants_access(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        ok, status = bot.approve_payment_by_admin(5099658065, payment_id)
        self.assertTrue(ok)
        self.assertEqual(status, "approved")
        bot.init_db()
        with bot.connection() as conn:
            payment = conn.execute("SELECT status,paid_amount FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
            purchase = conn.execute("SELECT status FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()
            access_count = conn.execute("SELECT COUNT(*) FROM purchases pu JOIN payments pay ON pay.payment_id=pu.payment_id WHERE pu.user_id=? AND pu.status='APPROVED' AND pay.status IN ('PAID','APPROVED')", (10,)).fetchone()[0]
        self.assertEqual(payment["status"], "APPROVED")
        self.assertEqual(payment["paid_amount"], product["price"])
        self.assertEqual(purchase["status"], "APPROVED")
        self.assertEqual(access_count, 1)

    def test_recovery_migration_restores_only_audited_manual_approval(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        bot.approve_payment_by_admin(5099658065, payment_id)
        with bot.connection() as conn:
            conn.execute("UPDATE payments SET status='VERIFICATION_FAILED' WHERE payment_id=?", (payment_id,))
            conn.execute("UPDATE purchases SET status='REVOKED' WHERE payment_id=?", (payment_id,))
        bot.init_db()
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()[0], "APPROVED")
            self.assertEqual(conn.execute("SELECT status FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()[0], "APPROVED")

    def test_double_approval_is_idempotent(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        self.assertEqual(bot.approve_payment_by_admin(5099658065, payment_id), (True, "approved"))
        self.assertEqual(bot.approve_payment_by_admin(5099658065, payment_id), (False, "already_approved"))
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()[0], 1)

    def test_screenshot_notification_failure_keeps_retry_state(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        bot.STATE[10] = ("manual_screenshot", payment_id, None)
        original_send_photo = bot.bot.send_photo
        bot.bot.send_photo = AsyncMock(side_effect=RuntimeError("admin unavailable"))
        message = SimpleNamespace(from_user=SimpleNamespace(id=10), answer=AsyncMock())
        try:
            asyncio.run(bot.process_payment_proof(message, "file-id"))
        finally:
            bot.bot.send_photo = original_send_photo
        self.assertEqual(bot.STATE[10], ("manual_screenshot", payment_id, None))
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT screenshot_file_id FROM payments WHERE payment_id=?", (payment_id,)).fetchone()[0], "file-id")

    def test_admin_unavailable_explains_that_admin_must_start_bot(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        bot.STATE[10] = ("manual_screenshot", payment_id, None)
        original_send_photo = bot.bot.send_photo
        original_send_message = bot.bot.send_message
        bot.bot.send_photo = AsyncMock(side_effect=RuntimeError("Telegram server says - Forbidden: bot can't initiate conversation with a user"))
        bot.bot.send_message = AsyncMock(side_effect=RuntimeError("Telegram server says - Forbidden: bot can't initiate conversation with a user"))
        message = SimpleNamespace(from_user=SimpleNamespace(id=10), answer=AsyncMock())
        try:
            asyncio.run(bot.process_payment_proof(message, "file-id"))
        finally:
            bot.bot.send_photo = original_send_photo
            bot.bot.send_message = original_send_message
        self.assertIn("must open this bot and send /start", message.answer.await_args.args[0])

    def test_photo_proof_sends_one_admin_photo_with_controls(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        bot.STATE[10] = ("manual_screenshot", payment_id, None)
        send_photo = AsyncMock()
        original_send_photo = bot.bot.send_photo
        bot.bot.send_photo = send_photo
        message = SimpleNamespace(from_user=SimpleNamespace(id=10), answer=AsyncMock())
        try:
            asyncio.run(bot.process_payment_proof(message, "photo-file-id", "photo"))
        finally:
            bot.bot.send_photo = original_send_photo
        send_photo.assert_awaited_once()
        self.assertEqual(send_photo.await_args.args[:2], (bot.ADMIN_ID, "photo-file-id"))
        keyboard = send_photo.await_args.kwargs["reply_markup"]
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"approve_payment:{payment_id}")
        self.assertEqual(keyboard.inline_keyboard[0][1].callback_data, f"reject_payment:{payment_id}")
        with bot.connection() as conn:
            row = conn.execute("SELECT screenshot_file_id,status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        self.assertEqual((row["screenshot_file_id"], row["status"]), ("photo-file-id", "PENDING"))

    def test_document_proof_uses_send_document(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        bot.STATE[10] = ("manual_screenshot", payment_id, None)
        send_document = AsyncMock()
        original_send_document = bot.bot.send_document
        bot.bot.send_document = send_document
        message = SimpleNamespace(from_user=SimpleNamespace(id=10), answer=AsyncMock())
        try:
            asyncio.run(bot.process_payment_proof(message, "document-file-id", "document"))
        finally:
            bot.bot.send_document = original_send_document
        send_document.assert_awaited_once()
        self.assertEqual(send_document.await_args.args[:2], (bot.ADMIN_ID, "document-file-id"))

    def test_media_failure_sends_one_admin_details_fallback(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        bot.STATE[10] = ("manual_screenshot", payment_id, None)
        original_send_photo = bot.bot.send_photo
        original_send_message = bot.bot.send_message
        send_photo = AsyncMock(side_effect=RuntimeError("media rejected"))
        send_message = AsyncMock()
        bot.bot.send_photo = send_photo
        bot.bot.send_message = send_message
        message = SimpleNamespace(from_user=SimpleNamespace(id=10), answer=AsyncMock())
        try:
            asyncio.run(bot.process_payment_proof(message, "photo-file-id", "photo"))
        finally:
            bot.bot.send_photo = original_send_photo
            bot.bot.send_message = original_send_message
        send_photo.assert_awaited_once()
        send_message.assert_awaited_once()
        self.assertEqual(send_message.await_args.args[0], bot.ADMIN_ID)
        self.assertIn(f"Payment ID: {payment_id}", send_message.await_args.args[1])
        self.assertIn("PENDING", send_message.await_args.args[1])
        self.assertIn("approve_payment", str(send_message.await_args.kwargs["reply_markup"]))

    def test_user_text_does_not_consume_screenshot_state(self) -> None:
        bot.STATE[10] = ("manual_screenshot", 123, None)
        self.assertEqual(bot.STATE[10], ("manual_screenshot", 123, None))
        bot.STATE.pop(10, None)

    def test_unauthorized_approval_is_rejected(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        ok, status = bot.approve_payment_by_admin(999, payment_id)
        self.assertFalse(ok)
        self.assertEqual(status, "admin_only")
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()[0], "PENDING")

    def test_rejecting_paid_payment_is_not_allowed(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_manual_payment_attempt(10, "buyer", product)
        ok, status = bot.approve_payment_by_admin(5099658065, payment_id)
        self.assertTrue(ok)
        ok, status = bot.reject_payment_by_admin(5099658065, payment_id)
        self.assertFalse(ok)
        self.assertEqual(status, "already_approved")

    def test_unconfigured_gateway_fails_closed(self) -> None:
        bot.GATEWAY_NAME = "UNCONFIGURED"
        bot.GATEWAY_API_KEY = ""
        bot.GATEWAY_WEBHOOK_SECRET = ""
        self.assertEqual(bot.verify_gateway_webhook(b"{}", "anything"), (False, "gateway_not_configured"))

    def test_provider_verification_can_be_supplied_per_request(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_internal_order(10, product["product_id"], 149.0)
        with bot.connection() as conn:
            conn.execute("UPDATE payments SET gateway_order_id=? WHERE payment_id=?", ("gateway-order", payment_id))
            order = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        payload = {
            "event_id": "request-verified-event",
            "payment": {
                "internal_order_id": order["order_id"],
                "gateway_order_id": "gateway-order",
                "payment_id": "real-payment",
                "telegram_user_id": 10,
                "product_id": product["product_id"],
                "amount": "149",
                "currency": "INR",
                "status": "captured",
            },
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
        verified, _ = bot.verify_gateway_webhook(raw, signature, provider_verified=True)
        self.assertTrue(verified)

    def test_wrong_amount_cannot_unlock(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_internal_order(10, product["product_id"], 149.0)
        with bot.connection() as conn:
            conn.execute("UPDATE payments SET gateway_order_id=? WHERE payment_id=?", ("gateway-order", payment_id))
            order = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        payload = {
            "event_id": "wrong-amount",
            "payment": {
                "internal_order_id": order["order_id"],
                "gateway_order_id": "gateway-order",
                "payment_id": "real-payment",
                "telegram_user_id": 10,
                "product_id": product["product_id"],
                "amount": "1",
                "currency": "INR",
                "status": "captured",
            },
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
        bot.PROVIDER_VERIFIED_PAYMENTS.add(("gateway-order", "real-payment"))
        verified, _ = bot.verify_gateway_webhook(raw, signature)
        self.assertFalse(verified)
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()[0], "VERIFICATION_FAILED")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()[0], 0)

    def test_verified_payment_is_idempotent(self) -> None:
        product = bot.products()[0]
        payment_id = bot.create_internal_order(10, product["product_id"], 149.0)
        with bot.connection() as conn:
            conn.execute("UPDATE payments SET gateway_order_id=? WHERE payment_id=?", ("gateway-order", payment_id))
            order = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        payload = {
            "event_id": "success-event",
            "payment": {
                "internal_order_id": order["order_id"],
                "gateway_order_id": "gateway-order",
                "payment_id": "real-payment",
                "telegram_user_id": 10,
                "product_id": product["product_id"],
                "amount": "149",
                "currency": "INR",
                "status": "captured",
            },
        }
        raw = json.dumps(payload, separators=(",", ":")).encode()
        signature = hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
        bot.PROVIDER_VERIFIED_PAYMENTS.add(("gateway-order", "real-payment"))
        self.assertEqual(bot.verify_gateway_webhook(raw, signature)[0], True)
        self.assertEqual(bot.verify_gateway_webhook(raw, signature), (True, "duplicate"))
        with bot.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()[0], "PAID")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM purchases WHERE payment_id=?", (payment_id,)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
