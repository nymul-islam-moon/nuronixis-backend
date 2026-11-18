"""Built-in Privacy Policy and Terms of Service.

Shown until the admin saves their own text. They are rendered from the company
profile (name, address, phone, email, website), so changing the profile updates
them everywhere, and they describe what the system actually does:

  - the last few messages of a conversation, shown to the Page owner in the Messages screen, are kept in memory only (never in a
    database or on disk) and expire after chat_memory.TTL_HOURS (24);
  - orders stay in the system until the daily order export (a time the admin sets): then they go to the
    Page owner's own Google Sheet (if connected) and are deleted from the system; orders of a Page without
    a sheet are deleted after a few days (admin setting, 2 by default); the customer's name, phone and
    address of each order also go to the operator's Customers sheet; customer details are never re-used
    to pre-fill a later order;
  - technical server logs are kept for 12 hours (no per-Page conversation logs);
  - Page access tokens are stored encrypted;
  - data is processed by Meta (Messenger), the hosting provider, Cloudflare,
    an AI service provider and Google (Google Sheets);
  - deleting a Page deletes all of its data; the owner requests it in the app (Privacy & data),
    the admin approves (7-day window, usually 2 business days, always within 30 days), then the
    owner deletes immediately; no refund of a running period.

If any of that changes, change this file with it.
"""
from __future__ import annotations

from html import escape

EFFECTIVE_DATE = "November 18, 2026"
_LOG_RETENTION_HOURS = 12


def _contact(company: dict) -> str:
    """Contact lines for the company: only the fields that are filled in."""
    rows = [f"<strong>{escape(company['name'])}</strong>"]
    if company.get("address"):
        rows.append(escape(company["address"]))
    if company.get("phone"):
        rows.append(f"Phone: {escape(company['phone'])}")
    if company.get("email"):
        rows.append(f'Email: <a href="mailto:{escape(company["email"], quote=True)}">{escape(company["email"])}</a>')
    if company.get("website"):
        rows.append(f'Website: <a href="{escape(company["website"], quote=True)}">{escape(company["website"])}</a>')
    if not company.get("email") and company.get("support_url"):
        rows.append(f'Contact us on the <a href="{escape(company["support_url"], quote=True)}">{escape(company["product_name"])} Facebook Page</a>')
    return "<p>" + "<br>".join(rows) + "</p>"


def _how_to_reach(company: dict) -> str:
    if company.get("email"):
        return f'email <a href="mailto:{escape(company["email"], quote=True)}">{escape(company["email"])}</a>'
    if company.get("support_url"):
        return f'message the <a href="{escape(company["support_url"], quote=True)}">{escape(company["product_name"])} Facebook Page</a>'
    return "contact us using the details at the end of this page"


def _operator(company: dict) -> str:
    """"operated by X" when the business and the product have the same name, "a product of X" otherwise."""
    n = escape(company["name"])
    if company["name"].strip().lower() == company["product_name"].strip().lower():
        return f"operated by <strong>{n}</strong>, a business licensed by the Dhaka North City Corporation, Bangladesh"
    return f"a product of <strong>{n}</strong>"


def privacy_policy(company: dict, retention_hours: int) -> str:
    n, p = escape(company["name"]), escape(company["product_name"])
    who_we_are = _operator(company)
    reach = _how_to_reach(company)
    return f"""
<h2>1. Who we are</h2>
<p>{p} is an AI sales assistant for Facebook Pages in Bangladesh. {who_we_are} ("we", "us"). It answers customers' messages on a Page's Messenger inbox, helps them find products and collects their orders for the Page owner to review.</p>
<p>Two kinds of people use {p}: a <strong>Page owner</strong> is a business that connects its Facebook Page to {p}; a <strong>customer</strong> is a person who sends a message to that Page. For what customers tell a Page, the Page owner decides why and how it is used, and {n} processes it on the Page owner's behalf to run the assistant. For the Page owner's own account information, {n} is responsible.</p>

<h2>2. Information we handle</h2>
<p><strong>Page owners:</strong> the login name and password (stored as a one-way hash), the business details you enter (business name, address, phone, delivery and payment settings), your products and prices, and your subscription and payment records. When you connect a Page through Facebook Login for Business we receive the Page id, name and profile picture, the Facebook user id of the person who connected it, and a Page access token, which we store encrypted.</p>
<p><strong>Customers:</strong> the Messenger page-scoped id Meta gives us for the conversation, the text of your messages, the assistant's replies, your cart, and the order details you choose to send: name, phone number, delivery address, payment method, payment phone number and transaction id. We do not receive your Facebook profile, friends list or email address from Meta.</p>
<p><strong>Technical:</strong> IP addresses and request logs, used for security and to limit abuse.</p>

<h2>3. How we use it</h2>
<ul>
<li>to reply to customers on a Page's behalf, search the Page's products and collect orders;</li>
<li>to show each order to the Page owner, who reviews and confirms it;</li>
<li>to run subscriptions and billing;</li>
<li>to keep the service secure, prevent abuse and fix faults.</li>
</ul>
<p>We do not sell personal data and we do not use messages for advertising.</p>

<h2>4. Artificial intelligence</h2>
<p>To understand a customer's request and prepare a reply, the text of the message and the Page's product information are sent to an AI service provider. The assistant does not confirm orders and does not handle payments: the Page owner reviews and confirms every order.</p>

<h2>5. Who we share it with</h2>
<ul>
<li><strong>Meta:</strong> the Messenger Platform delivers customers' messages to us and carries our replies back.</li>
<li><strong>Our hosting provider</strong>, which runs the servers.</li>
<li><strong>Cloudflare</strong>, which protects the network and provides the human check on login.</li>
<li><strong>Our AI service provider</strong>, as described above.</li>
<li><strong>Google (Google Sheets)</strong>: order records are saved to a spreadsheet in the Page owner's own Google account when the owner connects one, and each order's customer name, phone number and address to the operator's Customers spreadsheet.</li>
<li><strong>The Page owner</strong>, who sees their own customers' messages and orders.</li>
<li><strong>Our sales team</strong>, who register Pages for Page owners. A sales team member can see only the Pages they registered: the Page's name, its Facebook connection and subscription status, and its product list. They cannot see customers, messages or orders.</li>
</ul>
<p>We share data only as needed to run the service.</p>

<h2>6. How long we keep it</h2>
<ul>
<li>The last few messages of a customer's conversation are kept in memory only, never written to a database or disk, for at most {retention_hours} hours after the last message so the assistant can follow the conversation. They are then deleted automatically.</li>
<li>The Page owner sees the same messages, with the customer's name and profile picture from Messenger (the picture is loaded from Facebook, we do not store it), in their Messages screen: what the customer wrote, what the assistant answered and what the Page owner wrote. They disappear from that screen and from our memory together, {retention_hours} hours after the customer's last message. Nothing older is fetched from Meta; older history stays in Messenger.</li>
<li>Orders stay in {p} until the daily order export, usually within a day. The export saves them to the Page owner's own Google Sheet (when the owner has connected one) and deletes them from {p}; orders of a Page without a sheet are deleted after a few days. From then on the Page owner keeps the order records in their own Google account.</li>
<li>Each customer's name, phone number and delivery address are also saved to the operator's Customers spreadsheet in Google Sheets: one entry per phone number, updated with the details of the customer's latest order. A customer can ask us to delete them (see "Your choices and rights"). Customer details are never kept to fill in a later order: customers type them for every order.</li>
<li>If a Page owner flags a customer for repeatedly placing fake orders, we keep that customer's Messenger ID, name, phone numbers (phone numbers only in scrambled form, for matching), delivery address and the owner's note for that Page only, for the number of days the owner chose, and then delete them. The owner can remove the flag at any time. While it lasts, the assistant does not reply to that customer.</li>
<li>Technical server logs (errors and request records, with tokens and long numbers masked) are kept for {_LOG_RETENTION_HOURS} hours and then deleted automatically.</li>
<li>When a Page is deleted from {p}, all of its data is deleted: products, orders, customer data, logs and cached data. When a subscription ends we keep the data for a limited grace period and then delete it.</li>
<li>If a Page owner removes {p} in Facebook Settings (Business Integrations), we disconnect the Page and delete the stored Facebook connection data (the Page access token and the link to the Facebook account).</li>
</ul>

<h2>7. Your choices and rights</h2>
<p><strong>Page owners</strong> can disconnect their Page at any time, remove {p} from Facebook, or ask to delete their account and all of its data in {p}, under <em>Privacy &amp; data</em>, as described on the <a href="/data-deletion">Data Deletion</a> page. We review a deletion request, usually within 2 business days and always within 30 days; once it is approved the owner deletes the account themselves, immediately. If you cannot sign in, you can ask us to delete it. You can also ask what we hold about you, and ask us to correct it: {reach}.</p>
<p><strong>Customers</strong> who messaged a Page should contact that Page: the Page owner decides about its customers' information, and it is deleted with the Page's data or automatically as described above. Your messages stay in the Page's Messenger inbox, which {p} does not control.</p>

<h2>8. Security</h2>
<p>All traffic uses HTTPS. Page access tokens are stored encrypted. Logins are protected by rate limits and a human check, and access to administration is limited to authorised people. No system is perfectly secure, but we work to keep your data safe and to delete it when it is no longer needed.</p>

<h2>9. Children</h2>
<p>{p} is not meant for children under 13, and we do not knowingly collect their data.</p>

<h2>10. Changes to this policy</h2>
<p>If we change this policy we will update this page and its effective date. Important changes will also be shown to Page owners.</p>

<h2>11. Contact</h2>
{_contact(company)}
"""


def terms_of_service(company: dict, retention_hours: int) -> str:
    n, p = escape(company["name"]), escape(company["product_name"])
    who_we_are = _operator(company)
    reach = _how_to_reach(company)
    return f"""
<h2>1. About these terms</h2>
<p>{p} is an AI sales assistant for Facebook Pages, {who_we_are} ("we", "us"). By connecting a Page to {p} or using it, you agree to these terms. If you do not agree, do not use the service.</p>

<h2>2. Your account</h2>
<p>Give accurate information, keep your login private, and connect only a Page you are allowed to manage. You are responsible for what happens under your account.</p>

<h2>3. Acceptable use</h2>
<ul>
<li>Sell only goods and services that are legal in Bangladesh and allowed by Meta's policies.</li>
<li>Follow the Meta Platform Terms, the Messenger Platform policies and the Facebook Community Standards.</li>
<li>Do not use {p} to send spam, mislead customers, harass people or break the law.</li>
</ul>
<p>We may suspend a Page that breaks these rules.</p>

<h2>4. How the assistant works</h2>
<p>The assistant replies to your customers using the products, prices and business details you provide. It uses AI and can make mistakes, so keep your product information accurate and up to date. The assistant collects orders; <strong>you review and confirm every order</strong>. {p} does not take payment: customers pay in the way you arrange with them. You are responsible for prices, stock, delivery, returns and customer service.</p>

<h2>5. Subscription and fees</h2>
<p>{p} is sold as packages with a number of messages, product slots and days of service, as shown when you buy. Access lasts for the period you paid for. When it ends the assistant stops replying; we keep your data for a limited grace period and then delete it, as described in the <a href="/privacy-policy">Privacy Policy</a>.</p>

<h2>6. Customer data</h2>
<p>You are responsible for using your customers' information lawfully. We process it on your behalf to run the assistant, as described in the <a href="/privacy-policy">Privacy Policy</a>. Customers' recent message text is deleted automatically after {retention_hours} hours. Orders leave {p} at the daily order export: they go to your own Google Sheet when you connect one (you keep those records and are responsible for them), otherwise they are deleted after a few days.</p>

<h2>7. Availability</h2>
<p>We work to keep {p} running but cannot promise it will always be available or error-free. The service depends on Meta's platform and other providers, and may be interrupted by their outages or by maintenance.</p>

<h2>8. Ending your use</h2>
<p>You can stop using {p} at any time and ask to delete your account and all of its data in the app (<em>Privacy &amp; data</em>), or ask us ({reach}). We review the request, usually within 2 business days and always within 30 days; once approved you delete the account yourself. Deleting is immediate and cannot be undone, and a paid period that is still running is not refunded. We may end or suspend access if these terms are broken. When your Page is deleted its data is deleted as described in the Privacy Policy.</p>

<h2>9. Ownership</h2>
<p>{n} owns the {p} service and its software. You keep ownership of your products, content and customer relationships, and you allow us to use them only to run the service for you.</p>

<h2>10. Limits of liability</h2>
<p>{p} is provided "as is". To the extent the law allows, {n} is not liable for lost sales, lost profit or indirect loss, or for mistakes in replies you did not review. Nothing in these terms limits liability that cannot be limited by law.</p>

<h2>11. Governing law</h2>
<p>These terms are governed by the laws of Bangladesh. Disputes are for the courts of Dhaka.</p>

<h2>12. Changes</h2>
<p>We may update these terms. The updated terms and their effective date are shown on this page; continuing to use {p} after a change means you accept it.</p>

<h2>13. Contact</h2>
{_contact(company)}
"""


RENDERERS = {"privacy": privacy_policy, "terms": terms_of_service}
