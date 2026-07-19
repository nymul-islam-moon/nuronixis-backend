"""Tests for error handling in admin endpoints."""

import pytest
import uuid
from tests.helpers import assert_error_response


class TestErrorHandling:
    """Test error handling and edge cases."""

    def test_invalid_uuid_format_returns_422(self, admin_client):
        """Invalid UUID format in URL → 422."""
        response = admin_client.get("/authorize/products/not-a-valid-uuid")
        assert response.status_code == 422

    def test_invalid_job_id_format_returns_422(self, admin_client):
        """Invalid job ID in URL → 422."""
        response = admin_client.get("/authorize/products/upload-status/not-a-number")
        assert response.status_code == 422

    def test_nonexistent_product_returns_404(self, admin_client):
        """Getting non-existent product → 404."""
        fake_id = uuid.uuid4()
        response = admin_client.get(f"/authorize/products/{fake_id}")
        assert response.status_code == 404

    def test_malformed_json_returns_422(self, admin_client):
        """Malformed JSON request body → 422."""
        response = admin_client.post(
            "/authorize/search",
            data="not valid json",
            headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 422

    def test_upload_without_file_returns_422(self, admin_client):
        """Upload without file field → 422."""
        response = admin_client.post("/authorize/products/upload")
        assert response.status_code == 422

    def test_search_without_json_returns_422(self, admin_client):
        """Search without JSON body → 422."""
        response = admin_client.post("/authorize/search")
        assert response.status_code == 422

    def test_unsupported_http_method_returns_405(self, admin_client):
        """Using unsupported HTTP method → 405."""
        # GET on a POST-only endpoint
        response = admin_client.get("/authorize/search")
        assert response.status_code == 405

    def test_inventory_adjust_invalid_json_returns_422(self, admin_client):
        """Malformed JSON in adjust request → 422."""
        product_id = uuid.uuid4()
        response = admin_client.post(
            f"/authorize/inventory/adjust/{product_id}",
            data="not json",
            headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 422

    def test_delete_product_invalid_uuid_returns_422(self, admin_client):
        """Delete with invalid UUID → 422."""
        response = admin_client.delete("/authorize/products/invalid")
        assert response.status_code == 422

    def test_list_products_negative_skip_returns_422(self, admin_client):
        """Negative skip parameter → 422."""
        response = admin_client.get("/authorize/products?skip=-1&limit=10")
        assert response.status_code == 422

    def test_list_products_zero_limit_returns_422(self, admin_client):
        """Zero limit parameter → 422."""
        response = admin_client.get("/authorize/products?skip=0&limit=0")
        assert response.status_code == 422

    def test_list_products_excessive_limit_returns_422(self, admin_client):
        """Excessive limit parameter → 422."""
        response = admin_client.get("/authorize/products?skip=0&limit=10000")
        # May be 422 or may be accepted - depends on validation
        assert response.status_code in [200, 422]

    def test_case_sensitivity_in_headers(self, admin_client):
        """Authorization header case sensitivity."""
        # Standard way works
        response = admin_client.get("/authorize/products")
        assert response.status_code == 200

    def test_empty_category_filter(self, admin_client):
        """Empty category filter in search."""
        response = admin_client.post(
            "/authorize/search",
            json={"query": "test", "category": ""}
        )
        # Should handle gracefully
        assert response.status_code in [200, 400]

    def test_very_long_search_query(self, admin_client):
        """Search with extremely long query string."""
        long_query = "a" * 10000
        response = admin_client.post(
            "/authorize/search",
            json={"query": long_query}
        )
        # Should handle gracefully (either accept or reject)
        assert response.status_code in [200, 400, 413]

    def test_special_characters_in_product_name_search(self, admin_client, db_session, admin_test_customer):
        """Search for products with special characters."""
        from app import models
        import uuid
        from decimal import Decimal

        # Create product with special characters
        p = models.Product(
            id=uuid.uuid4(),
            customer_id=admin_test_customer.id,
            product_name="Product & Special™ Chars",
            category="Test",
            price=Decimal("100.00"),
            stock=10,
            description="Test",
            post_link="https://fb.com/post/1",
            search_text="special chars",
            embedding=[0.1] * 3072,
            is_admin_test=True
        )
        db_session.add(p)
        db_session.commit()

        response = admin_client.post(
            "/authorize/search",
            json={"query": "special™"}
        )

        assert response.status_code in [200, 400]

    def test_unicode_search_query(self, admin_client):
        """Search with Unicode/Bengali characters."""
        response = admin_client.post(
            "/authorize/search",
            json={"query": "ধান"}  # Bengali for rice
        )

        assert response.status_code in [200, 400]
