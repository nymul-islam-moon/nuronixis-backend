#!/usr/bin/env python3
"""Test script for business_info refactor — verifies LLM-based answer from full business context."""

import asyncio
import sys
import json
from decimal import Decimal
from sqlalchemy.orm import Session

sys.path.insert(0, '/Projects/Python/CueBeeTest/backend')

from app.database import SessionLocal
from app import models, messenger

async def test_business_info_answer():
    """Simulate answering a business_info query using the new LLM-based flow."""
    db = SessionLocal()

    try:
        # Fetch a real customer with business_info configured
        customer = db.query(models.Customer).filter(
            models.Customer.business_address.isnot(None)
        ).first()

        if not customer:
            print("❌ No customer with business_info found")
            return False

        print(f"✅ Found customer: {customer.id}")
        print(f"   Name: {customer.name}")
        print(f"   Address: {customer.business_address}")
        print(f"   Delivery inside: {customer.delivery_charge_inside}")
        print(f"   Business hours: {customer.business_hours}")
        print(f"   Return policy: {customer.return_policy}")

        # Test queries
        test_cases = [
            ("What is your delivery charge?", "en"),
            ("ডেলিভারি চার্জ কত?", None),  # Bangla (None means default Bangla)
            ("Do you have a return policy?", "en"),
            ("রিটার্ন পলিসি আছে?", None),
        ]

        print("\n" + "="*60)
        print("TESTING BUSINESS_INFO LLM ANSWERS")
        print("="*60)

        for question, lang in test_cases:
            print(f"\n📝 Question ({lang or 'bn'}): {question}")
            try:
                reply = await messenger._answer_business_info_query(customer, question, lang)
                print(f"💬 Reply:\n{reply}")
                print("-" * 60)
            except Exception as e:
                print(f"❌ Error: {e}")
                return False

        print("\n✅ All tests passed!")
        return True

    finally:
        db.close()

if __name__ == "__main__":
    success = asyncio.run(test_business_info_answer())
    sys.exit(0 if success else 1)
