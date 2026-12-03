import os
import sys
sys.path.insert(0, '/Projects/Python/CueBeeTest/backend')

from app.database import SessionLocal, engine
from app import models

print("=" * 70)
print("DATABASE STATE CHECK")
print("=" * 70)

db = SessionLocal()

try:
    # Check pages
    pages = db.query(models.Page).all()
    print(f"\n📄 PAGES: {len(pages)}")
    for page in pages:
        print(f"   - {page.page_name or page.page_username} (ID: {page.id})")

    # Check product uploads by status
    all_uploads = db.query(models.ProductUpload).all()
    print(f"\n📦 ALL PRODUCT UPLOADS: {len(all_uploads)}")
    
    statuses = {}
    for upload in all_uploads:
        status = upload.submission_status
        if status not in statuses:
            statuses[status] = []
        statuses[status].append(upload)
    
    for status, uploads in sorted(statuses.items()):
        print(f"\n   Status: {status} ({len(uploads)} uploads)")
        for upload in uploads[:3]:
            print(f"      - {upload.product_name} (Page: {upload.page_id})")

    # Check for pending (submitted_for_review, under_review)
    pending = db.query(models.ProductUpload).filter(
        models.ProductUpload.submission_status.in_(["submitted_for_review", "under_review"])
    ).all()
    print(f"\n📋 PENDING REVIEWS: {len(pending)}")
    for p in pending[:3]:
        print(f"   - {p.product_name}: {p.submission_status}")

    # Check live products
    products = db.query(models.Product).all()
    print(f"\n✅ LIVE PRODUCTS: {len(products)}")
    for prod in products[:3]:
        print(f"   - {prod.product_name}")

    print("\n" + "=" * 70)
    print("ANALYSIS:")
    print("=" * 70)
    
    if len(pages) == 0:
        print("❌ NO PAGES - Create a page first")
    else:
        print(f"✅ {len(pages)} page(s) exist")
        
    if len(pending) == 0:
        print("❌ NO PENDING REVIEWS - Page owner needs to submit products")
        print("   Solution: Go to page owner panel → Create product → Submit for review")
    else:
        print(f"✅ {len(pending)} pending product(s) ready for review")

finally:
    db.close()
