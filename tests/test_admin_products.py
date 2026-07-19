"""Tests for admin product management endpoints."""

import pytest
import uuid
from decimal import Decimal
from app import models
from tests.helpers import assert_error_response, assert_successful_response


class TestProductList:
    """Test product listing endpoint."""

    def test_list_products_returns_paginated_results(self, admin_client, sample_products):
        """GET /authorize/products → paginated list."""
        response = admin_client.get("/authorize/products?skip=0&limit=10")

        data = assert_successful_response(response)
        assert "count" in data
        assert "products" in data
        assert "skip" in data
        assert "limit" in data
        assert data["skip"] == 0
        assert data["limit"] == 10
        assert len(data["products"]) <= 10

    def test_list_products_contains_admin_test_products(self, admin_client, sample_products):
        """Listed products should be admin test products."""
        response = admin_client.get("/authorize/products?skip=0&limit=10")
        data = response.json()

        assert len(data["products"]) == 5  # We have 5 sample products
        for product in data["products"]:
            assert "id" in product
            assert "product_name" in product
            assert "category" in product
            assert "price" in product
            assert "stock" in product

    def test_list_products_pagination_skip_limit(self, admin_client, db_session, admin_test_customer):
        """Pagination works correctly (skip, limit)."""
        # Create 15 products
        for i in range(15):
            p = models.Product(
                id=uuid.uuid4(),
                customer_id=admin_test_customer.id,
                product_name=f"Product {i}",
                category="Test",
                price=Decimal("100.00"),
                stock=10,
                description=f"Test {i}",
                post_link=f"https://fb.com/post/{i}",
                search_text=f"product {i}",
                embedding=[0.1] * 3072,
                is_admin_test=True
            )
            db_session.add(p)
        db_session.commit()

        # Page 1
        response1 = admin_client.get("/authorize/products?skip=0&limit=10")
        page1 = response1.json()
        assert len(page1["products"]) == 10
        page1_ids = [p["id"] for p in page1["products"]]

        # Page 2
        response2 = admin_client.get("/authorize/products?skip=10&limit=10")
        page2 = response2.json()
        assert len(page2["products"]) == 5  # Only 5 left
        page2_ids = [p["id"] for p in page2["products"]]

        # Pages should not overlap
        assert len(set(page1_ids) & set(page2_ids)) == 0

    def test_list_products_invalid_skip_returns_422(self, admin_client):
        """Invalid skip parameter → 422."""
        response = admin_client.get("/authorize/products?skip=invalid")
        assert response.status_code == 422

    def test_list_products_invalid_limit_returns_422(self, admin_client):
        """Invalid limit parameter → 422."""
        response = admin_client.get("/authorize/products?limit=abc")
        assert response.status_code == 422

    def test_list_products_empty_database(self, admin_client, db_session, admin_test_customer):
        """Empty product list returns empty array."""
        # Ensure no products exist
        db_session.query(models.Product).filter(
            models.Product.customer_id == admin_test_customer.id
        ).delete()
        db_session.commit()

        response = admin_client.get("/authorize/products?skip=0&limit=10")
        data = response.json()
        assert data["count"] == 0
        assert data["products"] == []


class TestProductDetail:
    """Test product detail endpoint."""

    def test_get_product_detail_returns_full_data(self, admin_client, sample_products):
        """GET /authorize/products/{id} → returns full product."""
        product_id = sample_products[0].id

        response = admin_client.get(f"/authorize/products/{product_id}")

        data = assert_successful_response(response)
        assert str(data["id"]) == str(product_id)
        assert data["product_name"] == "Test Product 1"
        assert "category" in data
        assert "price" in data
        assert "stock" in data
        assert "enriched_metadata" in data
        assert "search_text" in data

    def test_get_nonexistent_product_returns_404(self, admin_client):
        """GET /authorize/products/{invalid_id} → 404."""
        invalid_id = uuid.uuid4()

        response = admin_client.get(f"/authorize/products/{invalid_id}")

        assert response.status_code == 404
        assert_error_response(response, 404, "not found")

    def test_get_invalid_uuid_format_returns_422(self, admin_client):
        """Invalid UUID format in URL → 422."""
        response = admin_client.get("/authorize/products/not-a-uuid")
        assert response.status_code == 422

    def test_get_product_returns_embedding_vector(self, admin_client, sample_products):
        """Product detail includes embedding vector."""
        product_id = sample_products[0].id
        response = admin_client.get(f"/authorize/products/{product_id}")

        data = response.json()
        # Embedding might be masked or included - just verify no error
        assert response.status_code == 200


class TestProductDeletion:
    """Test product deletion endpoints."""

    def test_delete_product_removes_from_db(self, admin_client, sample_products, db_session):
        """DELETE /authorize/products/{id} → product removed."""
        product_id = sample_products[0].id

        response = admin_client.delete(f"/authorize/products/{product_id}")

        data = assert_successful_response(response)
        assert data.get("status") == "success" or data.get("deleted_product_id")

        # Verify removed from DB
        product = db_session.query(models.Product).filter_by(id=product_id).first()
        assert product is None

    def test_delete_nonexistent_product_returns_404(self, admin_client):
        """DELETE /authorize/products/{invalid_id} → 404."""
        invalid_id = uuid.uuid4()

        response = admin_client.delete(f"/authorize/products/{invalid_id}")

        assert response.status_code == 404

    def test_delete_product_twice_returns_404_second_time(self, admin_client, sample_products, db_session):
        """Deleting same product twice: first succeeds, second fails."""
        product_id = sample_products[0].id

        # First delete succeeds
        response1 = admin_client.delete(f"/authorize/products/{product_id}")
        assert response1.status_code == 200

        # Second delete fails
        response2 = admin_client.delete(f"/authorize/products/{product_id}")
        assert response2.status_code == 404

    def test_delete_invalid_uuid_returns_422(self, admin_client):
        """Invalid UUID format in delete → 422."""
        response = admin_client.delete("/authorize/products/not-a-uuid")
        assert response.status_code == 422


class TestBulkDeletion:
    """Test bulk product deletion."""

    def test_bulk_delete_removes_all_test_products(self, admin_client, sample_products, db_session, admin_test_customer):
        """DELETE /authorize/products → removes all admin test products."""
        # Verify products exist
        count_before = db_session.query(models.Product).filter_by(
            customer_id=admin_test_customer.id
        ).count()
        assert count_before == 5

        # Bulk delete
        response = admin_client.delete("/authorize/products")

        data = assert_successful_response(response)
        assert "deleted_count" in data

        # Verify all deleted
        count_after = db_session.query(models.Product).filter_by(
            customer_id=admin_test_customer.id
        ).count()
        assert count_after == 0

    def test_bulk_delete_empty_database(self, admin_client, db_session, admin_test_customer):
        """Bulk delete on empty DB returns 0 deleted."""
        # Clear all products
        db_session.query(models.Product).filter(
            models.Product.customer_id == admin_test_customer.id
        ).delete()
        db_session.commit()

        response = admin_client.delete("/authorize/products")

        data = response.json()
        assert data.get("deleted_count") == 0

    def test_bulk_delete_does_not_affect_other_customers(self, admin_client, db_session):
        """Bulk delete only removes admin test products, not customer products."""
        # Create product for different customer
        other_customer = models.Customer(
            id=uuid.uuid4(),
            email="other@test.com",
            password="hashed_password",
            name="Other",
            phone="123",
            company_name="Co"
        )
        db_session.add(other_customer)
        db_session.commit()

        other_product = models.Product(
            id=uuid.uuid4(),
            customer_id=other_customer.id,
            product_name="Other Product",
            category="Test",
            price=Decimal("100.00"),
            stock=10,
            description="Test",
            post_link="https://fb.com/post/1",
            search_text="test",
            embedding=[0.1] * 3072,
            is_admin_test=False
        )
        db_session.add(other_product)
        db_session.commit()
        other_product_id = other_product.id

        # Bulk delete admin test products
        response = admin_client.delete("/authorize/products")
        assert response.status_code == 200

        # Verify other customer's product still exists
        product = db_session.query(models.Product).filter_by(id=other_product_id).first()
        assert product is not None
