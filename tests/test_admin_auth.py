"""Authentication tests for admin endpoints."""

import pytest
from datetime import datetime, timedelta
from app.core import auth
from tests.helpers import assert_error_response


class TestAdminAuthentication:
    """Test authentication and authorization for admin endpoints."""

    def test_missing_token_returns_401(self, plain_client):
        """GET /authorize/products without token → 401."""
        response = plain_client.get("/authorize/products")
        assert response.status_code == 401

    def test_invalid_token_returns_401(self, plain_client):
        """GET /authorize/products with malformed token → 401."""
        response = plain_client.get(
            "/authorize/products",
            headers={"Authorization": "Bearer invalid_token_xyz"}
        )
        assert response.status_code == 401

    def test_missing_bearer_prefix_returns_401(self, plain_client):
        """Authorization header without 'Bearer' prefix → 401."""
        response = plain_client.get(
            "/authorize/products",
            headers={"Authorization": "jwt_token_without_bearer"}
        )
        assert response.status_code == 401

    def test_customer_token_on_admin_endpoint_returns_401(self, plain_client, customer_token):
        """Customer token used on admin endpoint → 401."""
        response = plain_client.get(
            "/authorize/products",
            headers={"Authorization": f"Bearer {customer_token}"}
        )
        assert response.status_code == 401
        assert_error_response(response, 401, "Not authorized")

    def test_valid_admin_token_succeeds(self, admin_client):
        """GET /authorize/products with valid admin token → 200."""
        response = admin_client.get("/authorize/products")
        assert response.status_code == 200

    def test_empty_authorization_header_returns_401(self, plain_client):
        """Empty Authorization header → 401."""
        response = plain_client.get(
            "/authorize/products",
            headers={"Authorization": ""}
        )
        assert response.status_code == 401

    def test_admin_can_access_upload_endpoint(self, admin_client, sample_csv_content):
        """Admin can access upload endpoint."""
        response = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("test.csv", sample_csv_content)}
        )
        # Should not get 401, may be 200 or validation error
        assert response.status_code != 401

    def test_admin_can_access_search_endpoint(self, admin_client):
        """Admin can access search endpoint."""
        response = admin_client.post(
            "/authorize/search",
            json={"query": "test"}
        )
        # Should not get 401
        assert response.status_code != 401

    def test_admin_can_access_inventory_endpoint(self, admin_client):
        """Admin can access inventory endpoint."""
        response = admin_client.get("/authorize/inventory/snapshot")
        assert response.status_code != 401

    def test_customer_cannot_access_admin_upload(self, plain_client, customer_token, sample_csv_content):
        """Customer token denied access to /authorize/products/upload."""
        response = plain_client.post(
            "/authorize/products/upload",
            headers={"Authorization": f"Bearer {customer_token}"},
            files={"file": ("test.csv", sample_csv_content)}
        )
        assert response.status_code == 401

    def test_customer_cannot_access_admin_search(self, plain_client, customer_token):
        """Customer token denied access to /authorize/search."""
        response = plain_client.post(
            "/authorize/search",
            headers={"Authorization": f"Bearer {customer_token}"},
            json={"query": "test"}
        )
        assert response.status_code == 401

    def test_customer_cannot_access_admin_inventory(self, plain_client, customer_token):
        """Customer token denied access to /authorize/inventory/snapshot."""
        response = plain_client.get(
            "/authorize/inventory/snapshot",
            headers={"Authorization": f"Bearer {customer_token}"}
        )
        assert response.status_code == 401
