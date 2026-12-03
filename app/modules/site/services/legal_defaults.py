"""Built-in Privacy Policy and Terms of Service, in English and Bangla.

Shown until the admin saves their own text. Simple wording. Rendered from the company profile (name, address,
phone, email, website), so changing the profile updates them everywhere. Internal details are kept out on purpose.
"""
from __future__ import annotations

from html import escape

EFFECTIVE_DATE = "November 24, 2026"


def _contact(company: dict, lang: str) -> str:
    """Contact lines for the company: only the fields that are filled in."""
    rows = [f"<strong>{escape(company['name'])}</strong>"]
    if company.get("address"):
        rows.append(escape(company["address"]))
    if company.get("phone"):
        rows.append(f"{'Phone' if lang == 'en' else 'ফোন'}: {escape(company['phone'])}")
    if company.get("email"):
        rows.append(f'{"Email" if lang == "en" else "ইমেইল"}: <a href="mailto:{escape(company["email"], quote=True)}">{escape(company["email"])}</a>')
    if company.get("website"):
        rows.append(f'{"Website" if lang == "en" else "ওয়েবসাইট"}: <a href="{escape(company["website"], quote=True)}">{escape(company["website"])}</a>')
    if not company.get("email") and company.get("support_url"):
        page = escape(company["product_name"])
        rows.append(f'<a href="{escape(company["support_url"], quote=True)}">{page} Facebook Page</a>' if lang == "en"
                    else f'<a href="{escape(company["support_url"], quote=True)}">{page} ফেসবুক পেজ</a>')
    return "<p>" + "<br>".join(rows) + "</p>"


def _privacy_en(company: dict) -> str:
    n, p = escape(company["name"]), escape(company["product_name"])
    return f"""
<p><em>Effective date: {EFFECTIVE_DATE}</em></p>

<h2>1. About this policy</h2>
<p>As per company policy, {p} uses Facebook Messenger messages to help your business reply to customers and take orders. {n} runs {p}.</p>

<h2>2. What we handle</h2>
<ul>
<li><strong>Messenger messages</strong> that come into the system from your Facebook Page, and the replies sent from the system.</li>
<li><strong>Order details</strong> that a customer gives in the chat, such as name, phone number and delivery address.</li>
<li><strong>Your business details</strong>: your Page, products, prices, delivery and payment settings.</li>
<li><strong>Your login and Facebook connection</strong>, stored securely.</li>
</ul>

<h2>3. Shop owner access</h2>
<p>The shop owner can see the messages and orders of its own Page and handle them from its panel: reply, confirm, change or cancel orders, and manage its customers.</p>

<h2>4. Our access and actions</h2>
<p>As per company policy, we can see the messages that come into the system. We do not change the messages we receive. We send only the replies the shop writes, and we change data only when the shop asks for it from its panel.</p>
<p>As per company policy, we can delete, handle or change any data at any time.</p>

<h2>5. How we use it</h2>
<ul>
<li>to reply to customers and take orders for the shop owner;</li>
<li>to show messages and orders to the shop owner;</li>
<li>to run subscriptions and keep the service secure.</li>
</ul>
<p>We do not sell personal data.</p>

<h2>6. AI</h2>
<p>To prepare replies, the message text and the shop's product information are processed by an AI service. The shop owner reviews and confirms every order.</p>

<h2>7. Who else handles the data</h2>
<p>Meta (Facebook Messenger), trusted hosting and security providers, and Google when the shop connects its Google account. We share data only as needed to run the service.</p>

<h2>8. Deleting a Page</h2>
<p>A shop owner can ask to delete its Page at any time, in the app under <em>Privacy &amp; data</em>, or as described on our <a href="/data-deletion">Data Deletion</a> page. The Page and all of its data are removed within 24 hours, including products, customers, orders, messages and payment records. After that, we keep no record of the Page.</p>

<h2>9. Security</h2>
<p>All traffic is encrypted. Access to the system is limited to authorised people.</p>

<h2>10. Children</h2>
<p>{p} is not for children, and we do not knowingly collect their data.</p>

<h2>11. Changes</h2>
<p>We may update this policy. The effective date above shows the latest version.</p>

<h2>12. Contact</h2>
{_contact(company, "en")}
"""


def _privacy_bn(company: dict) -> str:
    n, p = escape(company["name"]), escape(company["product_name"])
    return f"""
<p><em>কার্যকর তারিখ: ২৪ নভেম্বর ২০২৬</em></p>

<h2>১. এই নীতি সম্পর্কে</h2>
<p>কোম্পানির নীতি অনুযায়ী, {p} আপনার ব্যবসাকে কাস্টমারদের উত্তর দিতে এবং অর্ডার নিতে ফেসবুক মেসেঞ্জার বার্তা ব্যবহার করে। {n} {p} পরিচালনা করে।</p>

<h2>২. আমরা যে তথ্য পাই</h2>
<ul>
<li><strong>মেসেঞ্জার বার্তা</strong> যা আপনার ফেসবুক পেজ থেকে সিস্টেমে আসে, এবং সিস্টেম থেকে পাঠানো উত্তর।</li>
<li><strong>অর্ডারের তথ্য</strong> যা কাস্টমার চ্যাটে দেন, যেমন নাম, ফোন নম্বর ও ডেলিভারির ঠিকানা।</li>
<li><strong>আপনার ব্যবসার তথ্য</strong>: আপনার পেজ, পণ্য, দাম, ডেলিভারি ও পেমেন্টের সেটিংস।</li>
<li><strong>আপনার লগইন ও ফেসবুক সংযোগ</strong>, নিরাপদভাবে রাখা হয়।</li>
</ul>

<h2>৩. শপ মালিকের অধিকার</h2>
<p>শপ মালিক তার নিজের পেজের বার্তা ও অর্ডার দেখতে পারেন এবং নিজের প্যানেল থেকে সেগুলো পরিচালনা করতে পারেন: উত্তর দেওয়া, অর্ডার নিশ্চিত, পরিবর্তন বা বাতিল করা, এবং কাস্টমার পরিচালনা।</p>

<h2>৪. আমাদের অধিকার ও কার্যক্রম</h2>
<p>কোম্পানির নীতি অনুযায়ী, সিস্টেমে আসা বার্তাগুলো আমরা দেখতে পারি। আমরা প্রাপ্ত বার্তায় কোনো পরিবর্তন করি না। আমরা শুধু শপের লেখা উত্তর পাঠাই, এবং শপ তার প্যানেল থেকে চাইলেই তথ্যে পরিবর্তন করি।</p>
<p>কোম্পানির নীতি অনুযায়ী, যেকোনো সময় যেকোনো তথ্য আমরা মুছতে, পরিচালনা করতে বা পরিবর্তন করতে পারি।</p>

<h2>৫. আমরা তথ্য কীভাবে ব্যবহার করি</h2>
<ul>
<li>শপ মালিকের পক্ষে কাস্টমারদের উত্তর দিতে ও অর্ডার নিতে;</li>
<li>শপ মালিককে বার্তা ও অর্ডার দেখাতে;</li>
<li>সাবস্ক্রিপশন চালাতে এবং সেবা নিরাপদ রাখতে।</li>
</ul>
<p>আমরা ব্যক্তিগত তথ্য বিক্রি করি না।</p>

<h2>৬. এআই</h2>
<p>উত্তর তৈরির জন্য বার্তার লেখা ও শপের পণ্যের তথ্য একটি এআই সেবার মাধ্যমে প্রক্রিয়া করা হয়। প্রতিটি অর্ডার শপ মালিক যাচাই করে নিশ্চিত করেন।</p>

<h2>৭. আর কারা তথ্য ব্যবহার করে</h2>
<p>মেটা (ফেসবুক মেসেঞ্জার), বিশ্বস্ত হোস্টিং ও নিরাপত্তা সেবা প্রদানকারী, এবং শপ তার গুগল অ্যাকাউন্ট যুক্ত করলে গুগল। সেবা চালাতে যতটুকু দরকার ততটুকুই আমরা তথ্য ভাগ করি।</p>

<h2>৮. পেজ মুছে ফেলা</h2>
<p>শপ মালিক যেকোনো সময় অ্যাপের <em>Privacy &amp; data</em> অংশে, অথবা আমাদের <a href="/data-deletion">Data Deletion</a> পাতায় বর্ণিত নিয়মে তার পেজ মুছে ফেলার অনুরোধ করতে পারেন। পেজ ও এর সব তথ্য ২৪ ঘণ্টার মধ্যে মুছে ফেলা হয়, যার মধ্যে আছে পণ্য, কাস্টমার, অর্ডার, বার্তা ও পেমেন্টের রেকর্ড। এরপর আমরা ওই পেজের কোনো রেকর্ড রাখি না।</p>

<h2>৯. নিরাপত্তা</h2>
<p>সব যোগাযোগ এনক্রিপ্টেড। সিস্টেমে প্রবেশাধিকার শুধু অনুমোদিত ব্যক্তিদের।</p>

<h2>১০. শিশু</h2>
<p>{p} শিশুদের জন্য নয়, এবং আমরা জেনেশুনে তাদের তথ্য সংগ্রহ করি না।</p>

<h2>১১. পরিবর্তন</h2>
<p>আমরা এই নীতি হালনাগাদ করতে পারি। উপরের কার্যকর তারিখ থেকে সর্বশেষ সংস্করণ বোঝা যায়।</p>

<h2>১২. যোগাযোগ</h2>
{_contact(company, "bn")}
"""


def _terms_en(company: dict) -> str:
    n, p = escape(company["name"]), escape(company["product_name"])
    return f"""
<p><em>Effective date: {EFFECTIVE_DATE}</em></p>

<h2>1. About these terms</h2>
<p>{p} is an AI sales assistant for Facebook Pages, run by {n}. By using {p}, you agree to these terms.</p>

<h2>2. Your account</h2>
<p>Keep your login private and use only a Page you are allowed to manage. You are responsible for what happens under your account.</p>

<h2>3. Rules</h2>
<ul>
<li>Sell only goods and services that are legal in Bangladesh.</li>
<li>Follow Meta's platform terms and Facebook's rules.</li>
<li>Do not use {p} for spam, scams or harassment.</li>
</ul>
<p>As per company policy, {n} can suspend or end access for any breach of these terms.</p>
<p>If anyone breaks the rules, harms this application or misuses it, {n} has the right to take proper legal action against them according to the law of Bangladesh.</p>

<h2>4. How the assistant works</h2>
<p>The assistant replies to customers using the products, prices and details you provide. It uses AI and can make mistakes, so keep your information accurate. The assistant collects orders; <strong>you review and confirm every order</strong>. You are responsible for prices, stock, delivery, payment and customer service.</p>

<h2>5. Subscription</h2>
<p>{p} is sold as packages, as shown when you buy. Access lasts for the period you paid for.</p>

<h2>6. Availability</h2>
<p>We work to keep {p} running, but we cannot promise it will always be available. {p} depends on Facebook and other providers.</p>

<h2>7. Ending your use</h2>
<p>You can stop using {p} at any time. You can ask to delete your Page in the app under <em>Privacy &amp; data</em>. The Page and all of its data are removed within 24 hours. Deletion is final.</p>

<h2>8. Our rights</h2>
<p>As per company policy, {n} can handle, change, suspend or delete any data or account in {p} at any time.</p>

<h2>9. Limits</h2>
<p>{p} is provided "as is". {n} is not responsible for lost sales, lost profit or mistakes in replies that the shop did not review.</p>

<h2>10. Law</h2>
<p>These terms follow the laws of Bangladesh.</p>

<h2>11. Changes</h2>
<p>We may update these terms. Continuing to use {p} after a change means you accept it.</p>

<h2>12. Contact</h2>
{_contact(company, "en")}
"""


def _terms_bn(company: dict) -> str:
    n, p = escape(company["name"]), escape(company["product_name"])
    return f"""
<p><em>কার্যকর তারিখ: ২৪ নভেম্বর ২০২৬</em></p>

<h2>১. এই শর্তাবলী সম্পর্কে</h2>
<p>{p} ফেসবুক পেজের জন্য একটি এআই বিক্রয় সহকারী, যা {n} পরিচালনা করে। {p} ব্যবহার করে আপনি এই শর্তাবলীতে সম্মত হচ্ছেন।</p>

<h2>২. আপনার অ্যাকাউন্ট</h2>
<p>আপনার লগইন গোপন রাখুন এবং শুধু যে পেজ পরিচালনার অনুমতি আছে সেটিই ব্যবহার করুন। আপনার অ্যাকাউন্টে যা ঘটে তার দায়িত্ব আপনার।</p>

<h2>৩. নিয়মাবলী</h2>
<ul>
<li>বাংলাদেশে বৈধ পণ্য ও সেবাই বিক্রি করুন।</li>
<li>মেটার প্ল্যাটফর্ম শর্ত ও ফেসবুকের নিয়ম মেনে চলুন।</li>
<li>{p} স্প্যাম, প্রতারণা বা হয়রানির কাজে ব্যবহার করবেন না।</li>
</ul>
<p>কোম্পানির নীতি অনুযায়ী, এই শর্ত ভঙ্গ হলে {n} অ্যাক্সেস স্থগিত বা বন্ধ করতে পারে।</p>
<p>কেউ নিয়ম ভাঙলে, এই অ্যাপ্লিকেশনের ক্ষতি করলে বা অপব্যবহার করলে, {n} বাংলাদেশের আইন অনুযায়ী তাদের বিরুদ্ধে যথাযথ আইনি ব্যবস্থা নেওয়ার অধিকার রাখে।</p>

<h2>৪. সহকারী কীভাবে কাজ করে</h2>
<p>আপনার দেওয়া পণ্য, দাম ও তথ্য ব্যবহার করে সহকারী কাস্টমারদের উত্তর দেয়। এটি এআই ব্যবহার করে, তাই ভুল হতে পারে; তথ্য সঠিক ও হালনাগাদ রাখুন। সহকারী অর্ডার সংগ্রহ করে; <strong>প্রতিটি অর্ডার আপনি যাচাই করে নিশ্চিত করবেন</strong>। দাম, মজুদ, ডেলিভারি, পেমেন্ট ও কাস্টমার সেবার দায়িত্ব আপনার।</p>

<h2>৫. সাবস্ক্রিপশন</h2>
<p>{p} প্যাকেজ আকারে বিক্রি হয়, কেনার সময় যেভাবে দেখানো হয়। আপনি যে সময়ের জন্য মূল্য দিয়েছেন, সেই সময় পর্যন্ত সেবা চালু থাকে।</p>

<h2>৬. সেবার প্রাপ্যতা</h2>
<p>আমরা {p} চালু রাখতে কাজ করি, তবে সবসময় চালু থাকার নিশ্চয়তা দিতে পারি না। {p} ফেসবুক ও অন্যান্য সেবা প্রদানকারীর উপর নির্ভর করে।</p>

<h2>৭. ব্যবহার বন্ধ করা</h2>
<p>আপনি যেকোনো সময় {p} ব্যবহার বন্ধ করতে পারেন। অ্যাপের <em>Privacy &amp; data</em> অংশে গিয়ে আপনার পেজ মুছে ফেলার অনুরোধ করতে পারেন। পেজ ও এর সব তথ্য ২৪ ঘণ্টার মধ্যে মুছে ফেলা হয়। মোছা হলে তা আর ফেরানো যায় না।</p>

<h2>৮. আমাদের অধিকার</h2>
<p>কোম্পানির নীতি অনুযায়ী, {n} যেকোনো সময় {p}-এর যেকোনো তথ্য বা অ্যাকাউন্ট পরিচালনা, পরিবর্তন, স্থগিত বা মুছে ফেলতে পারে।</p>

<h2>৯. দায়সীমা</h2>
<p>{p} "যেমন আছে" সেই অবস্থায় দেওয়া হয়। শপ যে উত্তর যাচাই করেনি তার ভুল, হারানো বিক্রি বা লাভের জন্য {n} দায়ী নয়।</p>

<h2>১০. আইন</h2>
<p>এই শর্তাবলী বাংলাদেশের আইন অনুসরণ করে।</p>

<h2>১১. পরিবর্তন</h2>
<p>আমরা এই শর্তাবলী হালনাগাদ করতে পারি। পরিবর্তনের পরও {p} ব্যবহার চালালে আপনি তা মেনে নিচ্ছেন বোঝা যাবে।</p>

<h2>১২. যোগাযোগ</h2>
{_contact(company, "bn")}
"""


def privacy_policy(company: dict, lang: str = "en") -> str:
    return _privacy_bn(company) if lang == "bn" else _privacy_en(company)


def terms_of_service(company: dict, lang: str = "en") -> str:
    return _terms_bn(company) if lang == "bn" else _terms_en(company)


RENDERERS = {"privacy": privacy_policy, "terms": terms_of_service}
