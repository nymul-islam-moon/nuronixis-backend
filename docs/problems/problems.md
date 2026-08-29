# CueBee Bot — Known Problems (Go-Live Blockers)

Identified from live conversation log analysis on 2026-08-28.

---

1. Budget filter sticks permanently in session — even after an order is placed or the customer explicitly names a different product by full name, every subsequent product search keeps filtering by the budget the customer mentioned once, returning wrong products forever.
   Reason: Budget value is stored in session state and never cleared — not after an order, not after a new explicit product request, not after any event.
   Solution: Meet **Rahul**, who runs an online grocery shop called *Deshi Bazaar*. He built an AI chatbot using GPT-4 and vector search to help people order quickly via  chat. But in the early days, his chatbot had a massive, embarrassing flaw: **it suffered from "budget amnesia" and stuck to price limits forever.**

      Here is how the story unfolded, covering every single edge case, and how Rahul finally solved it once and for all.

      ---

      ### The Incident: A Shopping Nightmare

      One evening, a customer named **Tania** messaged the shop.

      * **Scenario 1 (Category Budget):** Tania asked, *"Do you have soybean oil under 500 taka?"* The bot saved `max_price: 500` and `category: oil` in its session memory. It returned the top 5 best-selling oils under 500 taka. Perfect so far.
      * **Scenario 2 (Refining within the same category):** Tania asked, *"Show me mustard oil instead."* Because Tania was still talking about *oil*, the bot kept the `max_price: 500` filter and showed top 5 mustard oils under 500 taka. This worked as intended.
      * **Scenario 3 (The System Break Down — Category Switch):** Next, Tania decided to buy sugar. She typed, *"Show me sugar options."* But the system's hardcoded memory forced the 500 taka filter onto sugar! Even worse, when she later asked for premium spices (*"Show me saffron"*), the bot kept filtering saffron under 500 taka and kept replying, *"Sorry, we have no products available,"* because organic saffron costs much more!
      * **Scenario 4 (Post-Order Leak):** Tania gave up on saffron, bought salt, and completed her order. But 2 minutes later, when she asked, *"What green teas do you have?"*, the chatbot *still* restricted her to under 500 taka because the session state was never wiped after checkout.

      Tania got frustrated and left. Rahul realized his AI was treating temporary constraints like permanent law.

      ---

      ### The Fix: How Rahul Built the Dynamic Context Engine

      Rahul redesigned his system's state engine to behave like an intelligent human clerk who listens carefully, remembers what matters, and forgets what is no longer relevant.

      Here is the step-by-step logic Rahul implemented to cover every edge case:

      ```
      [ User Message ] ──> [ GPT-4 Intent & Category Classifier ]
                                    │
            ┌───────────────────────┴───────────────────────┐
            ▼                                               ▼
      (Category Changed OR                             (Same Category)
      Order Completed OR                                    │
      Inactivity > 2 Mins)                                  ▼
            │                                     Retain Active Filters
            ▼                                     (e.g., max_price = 500)
      Clear State Memory
      (Reset max_price to null)

      ```

      **1. Intent & Context Parser (Before Vector Search)**
      Before running any database query, Rahul routed the message through GPT-4 Function Calling to analyze the user's *intent*:

      * Is the user changing the product category?
      * Did the user explicitly state a new budget, remove a budget, or change their mind?

      **2. Automatic Memory Wipe Rules (Context Flushing)**

      * **Rule A (Category Switch):** The exact moment the parsed `category` changes (e.g., from `oil` to `sugar`), the system immediately executes a **Memory Wipe** on `max_price`. Sugar searches default to standard sorting (e.g., Top 5 Best Sellers or Top 5 Lowest Price) without any price cap.
      * **Rule B (Order Confirmation):** Once the user clicks "Confirm Order" or completes checkout, the entire session state (category, budget, cart intent) is instantly wiped clean to `null`.
      * **Rule C (Inactivity Timeout):** If the user stops typing for 2–3 minutes, the session memory automatically expires. A fresh query after 3 minutes starts with a clean slate.

      **3. Handling General vs. Specific Queries**

      * **General queries without a category:** If a user opens with *"What products do you have under 300 taka?"*, the system avoids dumping 500 random items. Instead, it politely informs the user: *"We have hundreds of products across different categories! Please name a specific item (like rice, oil, or lentils) or visit our Facebook page [Link] to browse our catalog."*

      ---

      ### The Outcome

      Now, when Tania returns:

      1. She asks for **500 taka oil** $\rightarrow$ Bot shows top 5 oils under 500 taka.
      2. She refines to **mustard oil** $\rightarrow$ Bot remembers `500 taka` because she is still in the `oil` category.
      3. She switches to **sugar** $\rightarrow$ Bot recognizes the category switch, instantly wipes `500 taka`, and displays the top 5 sugars across all price ranges.
      4. She places an order $\rightarrow$ Session wipes automatically.

      By replacing static session variables with **Dynamic Context Flushing**, Rahul permanently eliminated wrong search results, lowered server overhead, and dramatically increased his store's conversion rate.

2. Product locked in session — cart_modify intent is detected but does nothing, so once a product enters the session context it cannot be changed no matter what the customer says.
   Reason: The cart_modify handler reads the intent label but does not actually update the active product in the session with the newly requested product.
   Solution: Fix the cart_modify handler to resolve the product from the customer's message and replace the current session product with it.

3. No multi-product / cart support — when a customer says they want to order another product, the bot repeats the same single-item order form and ignores the request.
   Reason: The session model holds only one active product at a time; there is no cart structure to accumulate multiple items.
   Solution: Introduce a cart list in session state so multiple products can be added, and update the order summary and payment form to reflect all cart items.

4. Pending order blocks all new orders — after a customer places one order (status: pending verification), any subsequent purchase attempt is rejected and the bot shows the old pending order instead of helping with the new request.
   Reason: The order_intent handler checks for a pending order and returns early if one exists, treating a single unverified order as a hard lock on the entire conversation.
   Solution: Remove the hard lock. A pending order should show a soft reminder only, then continue to process the new request normally.

5. Browse intent misclassified as order intent, and wrong product shown — when the customer said "i want rice under 200 taka" (browsing), the bot jumped straight to a payment order form for Nazirshail Rice (5kg) at ৳395, which is above the stated ৳200 budget.
   Reason: Two separate bugs: (a) the intent classifier treated a budget-scoped browse query as an order intent; (b) the product selected for the order form violated the budget constraint.
   Solution: Treat budget-scoped queries as product_search, not order_intent. Add a post-selection guard that verifies the chosen product price is within the stated budget before presenting it.

6. Session loses previous search results — when the customer asked "i want the previous rice list", the bot had no memory of the earlier tier=choose result set and instead showed the locked order form again.
   Reason: Search result lists are not stored in session; once the conversation moves past a result set there is no way to retrieve or re-display it.
   Solution: Store the last search result set (product list) in session state so it can be re-shown on request.

7. Delivery charge is hardcoded and incorrect — every order form shows a single fixed delivery charge of ৳150 regardless of delivery zone, but the business has multiple zone-based charges.
   Reason: The order form template uses a single hardcoded delivery charge constant instead of reading the actual zone configuration from the page/business settings.
   Solution: Pull delivery charge options from the page's delivery zone configuration and either show all zones or ask the customer for their area before quoting a charge.

8. Crash causes silent 2-minute dead zone for customer — the first "do you have any rice products?" message crashed with AttributeError and no response was sent; the customer had to resend the message two minutes later.
   Reason: bangla_search_terms in enriched_metadata is stored as a list but the code called .lower() on it directly (fixed 2026-08-28). No fallback or error reply was sent to the customer when the task failed.
   Solution: Bug is fixed. Additionally, add a generic fallback reply in the webhook worker so that if a task raises an unhandled exception, the customer receives an apology message instead of silence.
