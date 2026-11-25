"""Approval progress is counted per product: a product with all its variants counts once."""
from app.modules.catalog.services.job_tracker_service import product_counts


def _items(*pairs):
    return [{"upload_id": f"r{i}", "group": g, "status": s} for i, (g, s) in enumerate(pairs)]


def test_a_product_is_done_when_all_its_variants_are_finished():
    items = _items(("rice", "completed"), ("rice", "completed"), ("rice", "processing"),
                   ("polo", "completed"), ("polo", "completed"), ("sugar", "pending"))
    assert product_counts(items) == {"total_products": 3, "done_products": 1, "failed_products": 0}


def test_a_product_with_a_failed_variant_counts_as_failed_once_finished():
    items = _items(("rice", "completed"), ("rice", "failed"), ("polo", "completed"))
    assert product_counts(items) == {"total_products": 2, "done_products": 2, "failed_products": 1}


def test_jobs_without_products_keep_counting_rows():
    assert product_counts([{"upload_id": "csv-row-2", "status": "completed"}]) is None
    assert product_counts([]) is None
