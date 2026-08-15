"""Shared pytest fixtures for admin endpoint tests."""

import uuid
import pytest
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import Base, get_db
from app import models
from app.core import auth


# SQLite in-memory database for tests
TEST_DB_URL = "sqlite:///:memory:"
engine = create_engine(
    TEST_DB_URL,
    connect_args={"check_same_thread": False},
    poolclass=None  # Disable connection pooling for test DB
)

# Create tables
Base.metadata.create_all(bind=engine)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(scope="function")
def db_session():
    """Fresh database session per test with rollback."""
    connection = engine.connect()
    transaction = connection.begin()
    session = TestSessionLocal(bind=connection)

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db

    yield session

    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture(scope="function")
def admin_token(db_session):
    """Create valid admin JWT token."""
    admin = models.Admin(
        email="admin@test.com",
        password=auth.hash_password("admin_password")
    )
    db_session.add(admin)
    db_session.commit()

    token = auth.create_access_token({
        "email": admin.email,
        "type": "admin"
    })
    return token


@pytest.fixture(scope="function")
def admin_client(admin_token):
    """TestClient with admin authorization header."""
    client = TestClient(app)
    client.headers.update({
        "Authorization": f"Bearer {admin_token}"
    })
    return client


@pytest.fixture(scope="function")
def customer_token(db_session):
    """Create valid customer JWT token."""
    customer = models.Customer(
        id=uuid.uuid4(),
        email="customer@test.com",
        password=auth.hash_password("customer_password"),
        name="Test Customer",
        phone="0170000000",
        company_name="Test Company"
    )
    db_session.add(customer)
    db_session.commit()

    token = auth.create_access_token({
        "email": customer.email,
        "type": "customer"
    })
    return token


@pytest.fixture(scope="function")
def customer_client(customer_token):
    """TestClient with customer authorization header."""
    client = TestClient(app)
    client.headers.update({
        "Authorization": f"Bearer {customer_token}"
    })
    return client


@pytest.fixture(scope="function")
def admin_test_customer(db_session):
    """Pre-created admin test customer with reserved UUID."""
    customer = models.Customer(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        email="admin-test@test.com",
        password=auth.hash_password("test_password"),
        name="Admin Test Customer",
        phone="0170000000",
        company_name="Test Company"
    )
    db_session.add(customer)
    db_session.commit()
    return customer


@pytest.fixture(scope="function")
def sample_csv_content():
    """Valid CSV data for upload tests."""
    return """product_name,category,price,stock,description,post_link,discount_price
Basmati Rice,Rice,500,10,Premium quality rice,https://fb.com/post/1,450
Red Lentils,Lentils,200,20,Fresh red lentils,https://fb.com/post/2,
Green Chili,Vegetables,50,100,Fresh green chili,https://fb.com/post/3,45
Turmeric Powder,Spices,150,30,Pure turmeric,https://fb.com/post/4,140
Cumin Seeds,Spices,200,25,Organic cumin,https://fb.com/post/5,"""


@pytest.fixture(scope="function")
def sample_csv_missing_columns():
    """CSV with missing required columns."""
    return """product_name,category
Basmati Rice,Rice
Red Lentils,Lentils"""


@pytest.fixture(scope="function")
def sample_products(db_session, admin_test_customer):
    """Pre-created test products in database."""
    products = []
    for i in range(5):
        p = models.Product(
            id=uuid.uuid4(),
            customer_id=admin_test_customer.id,
            product_name=f"Test Product {i+1}",
            category="Test Category",
            price=Decimal("100.00"),
            stock=10,
            description=f"Description for test product {i+1}",
            post_link=f"https://fb.com/post/{i+1}",
            search_text=f"test product {i+1} searchable",
            embedding=[0.1] * 3072,  # 3072-dim fake vector
            enriched_metadata={"synonyms": ["test"], "translations": {"bn": "পরীক্ষা"}},
            is_admin_test=True
        )
        db_session.add(p)
        products.append(p)

    db_session.commit()
    return products


@pytest.fixture(scope="function")
def plain_client():
    """TestClient without authentication (for testing 401 errors)."""
    return TestClient(app)


@pytest.fixture(autouse=True)
def mock_external_services(monkeypatch):
    """Mock external LLM/API calls to speed up tests."""
    # These would be added if the services are called in routes
    # For now, we keep the real services but with fast test data
    pass
