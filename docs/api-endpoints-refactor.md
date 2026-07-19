# API Endpoints Refactoring — Complete Structure

## Overview
Refactored all customer settings into **4 semantic endpoints**, each with a clear purpose:

---

## 1. `/api/settings` — System/Service Control
**Purpose:** Control HOW your chatbot runs (on/off, schedule, timeouts, AI settings)

### GET `/api/settings`
Returns current system configuration.

**Response:**
```json
{
  "system_active": true,
  "timezone": "Asia/Dhaka",
  "weekly_schedule": {
    "monday": {"start": "09:00", "end": "21:00"},
    "tuesday": {"start": "09:00", "end": "21:00"},
    "wednesday": null,
    "thursday": {"start": "09:00", "end": "21:00"},
    "friday": {"start": "09:00", "end": "21:00"},
    "saturday": {"start": "10:00", "end": "18:00"},
    "sunday": null
  },
  "enable_ai_responses": true,
  "enable_webhook": true,
  "response_timeout_seconds": 30,
  "max_daily_messages_per_customer": null,
  "language_preference": "bn"
}
```

### PUT `/api/settings`
Update system control settings. Only provided fields are updated (others unchanged).

**Request:**
```json
{
  "system_active": false,
  "response_timeout_seconds": 60,
  "timezone": "UTC"
}
```

---

## 2. `/api/page-info` — Page/Contact Details
**Purpose:** Store YOUR business contact info and social media

### GET `/api/page-info`
Returns page and contact details.

**Response:**
```json
{
  "page_name": "CueBee Page",
  "owner_name": "Customer One",
  "owner_phone": "+8801786287789",
  "owner_email": "customerone@gmail.com",
  "business_phone": "+8801686287789",
  "business_email": "business@example.com",
  "social_media": {
    "instagram": "https://instagram.com/cuebee",
    "tiktok": "https://tiktok.com/@cuebee",
    "whatsapp": "+8801786287789"
  }
}
```

### PUT `/api/page-info`
Update page/contact information.

**Request:**
```json
{
  "owner_name": "New Name",
  "business_phone": "+8801234567890",
  "social_media": {
    "instagram": "https://instagram.com/newpage",
    "facebook": "https://facebook.com/newpage"
  }
}
```

---

## 3. `/api/business-info` — Business/Storefront Info
**Purpose:** Store business info that CUSTOMERS see (hours, delivery, policy, payment)

### GET `/api/business-info`
Returns business/storefront information.

**Response:**
```json
{
  "business_address": "Dhaka, Bangladesh",
  "delivery_charge_inside": 100,
  "delivery_charge_outside": 150,
  "max_delivery_days": 4,
  "accepted_payment_methods": {
    "bkash": "01786287789",
    "nagad": "01686287789",
    "rocket": "01886287789"
  },
  "cod": true,
  "delivery_charge_required": false,
  "business_hours": "9AM - 9PM Daily (Closed Sundays)",
  "return_policy": "30 days money back guarantee - full refund if product defective",
  "catalog_summary": "We offer groceries, food items, and fresh produce",
  "catalog_summary_en": "We offer groceries, food items, and fresh produce",
  "is_stock_management_active": true
}
```

### PUT `/api/business-info`
Update business/storefront information.

**Request:**
```json
{
  "business_hours": "24/7",
  "delivery_charge_inside": 80,
  "return_policy": "7 days money back guarantee"
}
```

---

## 4. `/api/analytics` — Usage Analytics (Phase 2)
**Purpose:** View usage statistics and performance metrics (Future implementation)

### GET `/api/analytics`
Returns analytics roadmap and what will be tracked.

**Response:**
```json
{
  "status": "coming_soon",
  "message": "Analytics dashboard coming in Phase 2",
  "roadmap": {
    "phase_1_completed": {
      "business_info": "Full business info storage & LLM-based answering",
      "system_control": "Master switch, weekly schedule, AI settings",
      "contact_management": "Page details, owner info, social media"
    },
    "phase_2_analytics": {
      "total_messages_received": "Count of all messages per timeframe",
      "total_customers": "Unique customer profiles",
      "messages_by_intent": {
        "business_info": "Questions about business info answered",
        "product_search": "Product search queries processed",
        "general_chat": "General greetings and small talk"
      },
      "response_metrics": {
        "avg_response_time_ms": "Average LLM response time",
        "cache_hit_rate": "Percentage of cached vs LLM responses",
        "uptime_percentage": "System availability"
      },
      "customer_insights": {
        "active_users_30d": "Customers active in last 30 days",
        "repeat_customers": "Customers with multiple interactions",
        "peak_hours": "When customers interact most"
      },
      "ai_performance": {
        "intent_classification_accuracy": "Percentage of correctly classified intents",
        "llm_cost_savings": "Money saved by using structured data vs LLM",
        "cache_savings": "API calls saved from caching"
      }
    },
    "phase_3_optimization": {
      "ai_tuning": "Fine-tune LLM prompts based on performance",
      "automation_rules": "Auto-respond to common queries",
      "customer_segmentation": "Different responses for different customer types",
      "export_reports": "PDF/CSV analytics reports"
    }
  }
}
```

---

## Summary

| Endpoint | Purpose | Use Case |
|----------|---------|----------|
| `/api/settings` | System Control | Turn chatbot on/off, set schedule, configure timeouts |
| `/api/page-info` | Contact Details | Store owner info, social media, contact phone/email |
| `/api/business-info` | Storefront Info | Hours, delivery, payment methods, policy (customer-facing) |
| `/api/analytics` | Usage Stats | View how chatbot is performing (Phase 2) |

All endpoints support **GET** to retrieve and **PUT** to update. None values in PUT requests are ignored (no accidental overwrites).
