# Telegram Video Hub

The bot uses one aiogram `Bot`, one `Dispatcher`, and SQLite. Product prices,
links, access duration, purchases, offers, referrals, and payment state are
stored in the database.

## First-time setup

1. In VS Code, open this `telegram-video-bot` folder.
2. Open the built-in terminal (**Terminal → New Terminal**).
3. Create a virtual environment:

   ```powershell
   py -m venv .venv
   ```

4. Activate it:

   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```

5. Install the packages:

   ```powershell
   pip install -r requirements.txt
   ```

6. Make a copy of `.env.example`, rename it to `.env`, and place your bot token
   only after `BOT_TOKEN=`. Do not put the token in source code or chat.
7. Start the bot:

   ```powershell
   python bot.py
   ```

## Payment configuration

Automatic payments are fail-closed until a real provider adapter is connected.
Set these values only with credentials from the selected provider:

```env
PAYMENT_GATEWAY=your_gateway_name
PAYMENT_GATEWAY_API_KEY=your_private_gateway_key
PAYMENT_GATEWAY_WEBHOOK_SECRET=your_webhook_secret
PAYMENT_WEBHOOK_HOST=127.0.0.1
PAYMENT_WEBHOOK_PORT=8080
```

The signed webhook endpoint is `/payments/webhook`. It must be exposed through
HTTPS by a reverse proxy or tunnel in production. The provider-specific
`PaymentGateway` adapter must implement order creation and server-side payment
lookup. Until then, automatic payments cannot create or unlock content.

Manual UPI is available as a fallback. Screenshots remain `PENDING`; only an
admin can approve a manual-UPI review. A screenshot, user message, payment ID,
or Telegram button cannot approve an automatic gateway payment.

Manual admin approvals are stored as `APPROVED` payments and create an
`APPROVED` purchase. They remain visible in **My Purchases** and can be
restored after a restart. Double-clicking approval or rejecting an approved
payment is blocked.

For the manual UPI flow, the default database setting is `viralhub@airtel`.
The admin can change it from **Payment Settings**. Each new payment snapshots
the current UPI ID and amount, so changing settings does not alter pending
payments. The bot generates a fresh encoded UPI URI and QR image for each new
payment attempt.

Telegram rejects custom `upi://` protocols directly in inline-button URLs. The
button therefore opens `PAYMENT_UPI_REDIRECT_BASE_URL`; the server redirects to
the exact snapshot-based `upi://` URI. Use a public HTTPS URL for production.

## Demo Channel configuration

Open `/admin` -> **Demo Settings**. Configure the fields in order:

1. **Demo Channel ID**: a numeric ID such as `-1001234567890`, or an `@username`
   for a public channel. An invite link is not a channel ID.
2. **Demo Channel Invite Link**: an `https://t.me/...` URL.
3. **Demo Content/Video Link**: the `http(s)` URL delivered after membership
   verification.
4. **Enable Demo**: enter `on` or `off`.

The bot validates the channel through Telegram and requires its own status to be
`administrator` or `creator`. For a private channel, use **Detect Demo Channel
ID** and forward a message from that channel to the bot. **Test Demo Channel**
rechecks the saved channel and administrator access.

## Operations

- Admin access is restricted to `ADMIN_ID` from `.env`.
- Admin can manage products, prices, links, offers, coupons, maintenance mode,
   backups, broadcasts, and transactions from `/admin`.
- Premium access is checked against the Telegram user ID, product, payment
   state, purchase expiry, and access logs.
- SQLite backups are created locally from the admin panel. Keep them outside
   public web directories and back them up securely.

## Use Codex in VS Code

Once the OpenAI Codex extension appears in VS Code, click the **Codex** icon in
the Activity Bar. Sign in to the ChatGPT account you use for Codex, then ask:

> Explain `bot.py` and help me add my own lawful demo content.

To keep the bot safe, do not add payment logic until a payment provider and
fulfilment rules have been selected.

## Add a Free Demo image

Put your own approved image in `assets` and name it `demo.jpg`. When a user
presses **Free Demo**, the bot will send that image with a short caption and a
button back to the main menu. Restart the bot after adding or replacing it.
