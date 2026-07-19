"""Test helper functions and utilities."""

import io
from decimal import Decimal


def create_csv_file(content: str, filename="test.csv"):
    """Create a CSV file-like object from string content."""
    return (filename, io.BytesIO(content.encode()))


def assert_admin_test_products_only(products: list, expected_count: int = None):
    """Verify products are admin test products only."""
    for product in products:
        assert product.get("is_admin_test") is True, "Non-admin product returned"
        assert product.get("customer_id") == "00000000-0000-0000-0000-000000000001", \
            "Product not from admin test customer"

    if expected_count is not None:
        assert len(products) == expected_count, \
            f"Expected {expected_count} products, got {len(products)}"


def assert_error_response(response, status_code: int, error_substring: str = None):
    """Assert API error response format."""
    assert response.status_code == status_code, \
        f"Expected {status_code}, got {response.status_code}: {response.text}"

    data = response.json()
    assert "detail" in data, "Missing 'detail' field in error response"

    if error_substring:
        assert error_substring.lower() in str(data["detail"]).lower(), \
            f"Expected '{error_substring}' in error message, got: {data['detail']}"


def assert_successful_response(response, expected_status: int = 200):
    """Assert successful API response."""
    assert response.status_code == expected_status, \
        f"Expected {expected_status}, got {response.status_code}: {response.text}"

    data = response.json()
    assert data is not None, "Response body is empty"
    return data


def generate_csv_content(num_products: int = 5, include_discount: bool = True):
    """Generate CSV content with specified number of products."""
    lines = ["product_name,category,price,stock,description,post_link"]
    if include_discount:
        lines[0] += ",discount_price"

    for i in range(num_products):
        line = f"Product {i+1},Category {(i % 3) + 1},{100 + i*10},{10 + i},Description {i+1},https://fb.com/post/{i+1}"
        if include_discount and i % 2 == 0:
            line += f",{90 + i*10}"
        else:
            line += ","
        lines.append(line)

    return "\n".join(lines)


def generate_invalid_csv_content():
    """Generate intentionally malformed CSV."""
    return 'product_name,category,price\n"unclosed quote,test,100'


def extract_product_ids(response_data: dict or list):
    """Extract product IDs from API response."""
    if isinstance(response_data, dict):
        if "products" in response_data:
            return [p["id"] for p in response_data["products"]]
        if "results" in response_data:
            return [r["id"] for r in response_data["results"]]

    if isinstance(response_data, list):
        return [p["id"] for p in response_data if "id" in p]

    return []
