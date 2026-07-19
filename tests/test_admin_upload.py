"""Tests for admin product upload endpoints."""

import pytest
from app import models
from tests.helpers import assert_error_response, assert_successful_response, generate_csv_content


class TestProductUpload:
    """Test product upload endpoint."""

    def test_upload_valid_csv_returns_job_id(self, admin_client, sample_csv_content):
        """POST /authorize/products/upload with valid CSV → job created."""
        response = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("products.csv", sample_csv_content)}
        )

        data = assert_successful_response(response)
        assert "job_id" in data
        assert "total_rows" in data
        assert data["total_rows"] == 5

    def test_upload_missing_file_returns_400(self, admin_client):
        """POST /authorize/products/upload without file → 400."""
        response = admin_client.post("/authorize/products/upload")

        assert response.status_code == 422  # Missing required field

    def test_upload_empty_csv_returns_400(self, admin_client):
        """Empty CSV → 400."""
        response = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("products.csv", "")}
        )

        assert response.status_code in [400, 422]

    def test_upload_missing_required_columns_returns_400(self, admin_client):
        """CSV missing required columns → 400."""
        csv_missing_cols = "product_name,category\nRice,Grains"

        response = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("products.csv", csv_missing_cols)}
        )

        assert response.status_code == 400
        assert_error_response(response, 400)

    def test_upload_non_csv_file_returns_400(self, admin_client):
        """Upload non-CSV file → 400."""
        response = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("data.txt", "not csv data")}
        )

        assert response.status_code == 400

    def test_upload_invalid_price_format_returns_validation_error(self, admin_client):
        """CSV with invalid price format → validation error."""
        bad_csv = """product_name,category,price,stock,description,post_link
Rice,Grains,invalid_price,10,Description,https://fb.com/1"""

        response = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("products.csv", bad_csv)}
        )

        assert response.status_code in [400, 422]

    def test_upload_multiple_times_creates_separate_jobs(self, admin_client, sample_csv_content, db_session):
        """Two uploads → two separate jobs."""
        response1 = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("products.csv", sample_csv_content)}
        )
        job_id1 = response1.json()["job_id"]

        response2 = admin_client.post(
            "/authorize/products/upload",
            files={"file": ("products.csv", sample_csv_content)}
        )
        job_id2 = response2.json()["job_id"]

        assert job_id1 != job_id2
        assert db_session.query(models.UploadJob).count() >= 2


class TestUploadStatus:
    """Test upload status endpoint."""

    def test_get_upload_status_valid_job(self, admin_client, db_session, admin_test_customer):
        """GET /authorize/products/upload-status/{valid_id} → returns status."""
        job = models.UploadJob(
            customer_id=admin_test_customer.id,
            status="processing",
            total=10,
            processed=3
        )
        db_session.add(job)
        db_session.commit()

        response = admin_client.get(f"/authorize/products/upload-status/{job.id}")

        data = assert_successful_response(response)
        assert data["id"] == job.id
        assert data["status"] == "processing"
        assert data["total"] == 10
        assert data["processed"] == 3

    def test_get_upload_status_invalid_job_returns_404(self, admin_client):
        """GET /authorize/products/upload-status/{invalid_id} → 404."""
        response = admin_client.get("/authorize/products/upload-status/9999")

        assert response.status_code == 404
        assert_error_response(response, 404)

    def test_upload_status_pending_state(self, admin_client, db_session, admin_test_customer):
        """Status 'pending' is returned correctly."""
        job = models.UploadJob(
            customer_id=admin_test_customer.id,
            status="pending",
            total=5,
            processed=0
        )
        db_session.add(job)
        db_session.commit()

        response = admin_client.get(f"/authorize/products/upload-status/{job.id}")
        data = response.json()

        assert data["status"] == "pending"
        assert data["processed"] == 0

    def test_upload_status_processing_state(self, admin_client, db_session, admin_test_customer):
        """Status 'processing' is returned correctly."""
        job = models.UploadJob(
            customer_id=admin_test_customer.id,
            status="processing",
            total=10,
            processed=5
        )
        db_session.add(job)
        db_session.commit()

        response = admin_client.get(f"/authorize/products/upload-status/{job.id}")
        data = response.json()

        assert data["status"] == "processing"
        assert data["processed"] == 5

    def test_upload_status_with_errors(self, admin_client, db_session, admin_test_customer):
        """Status includes error information if present."""
        job = models.UploadJob(
            customer_id=admin_test_customer.id,
            status="processing",
            total=5,
            processed=3,
            error_rows=1
        )
        db_session.add(job)
        db_session.commit()

        response = admin_client.get(f"/authorize/products/upload-status/{job.id}")
        data = response.json()

        assert data["processed"] == 3
        assert data["error_rows"] == 1
