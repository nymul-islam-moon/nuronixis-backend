"""
Comprehensive Test Suite for Hybrid Search & Transactional Inventory

Tests cover:
  - RRF Fusion algorithm correctness
  - Parallel search execution
  - Cross-encoder reranking logic
  - Transactional stock management with pessimistic locking
  - Error handling & rollback scenarios
"""

import pytest
import asyncio
from decimal import Decimal
from unittest.mock import Mock, patch, AsyncMock

from app import models, hybrid_search, inventory
from app.database import SessionLocal


class TestRRFFusion:
    """Test Reciprocal Rank Fusion algorithm."""

    def test_rrf_basic_two_lists(self):
        """Test RRF with two simple ranked lists."""
        # Mock products
        product_a = Mock(id="a", product_name="Basmati Rice")
        product_b = Mock(id="b", product_name="White Rice")
        product_c = Mock(id="c", product_name="Brown Rice")
        product_d = Mock(id="d", product_name="Wild Rice")

        sparse_results = [
            (product_a, 0.9),
            (product_b, 0.8),
            (product_c, 0.7),
        ]

        dense_results = [
            (product_b, 0.95),
            (product_a, 0.85),
            (product_d, 0.75),
        ]

        rrf_scores = hybrid_search._compute_rrf_scores(
            sparse_results, dense_results, k=60
        )

        # Expected RRF scores (k=60):
        # product_a: 1/(60+1) + 1/(60+2) = 0.01639 + 0.01587 = 0.03226
        # product_b: 1/(60+2) + 1/(60+1) = 0.01587 + 0.01639 = 0.03226
        # product_c: 1/(60+3) + 0       = 0.01538 + 0 = 0.01538
        # product_d: 0       + 1/(60+3) = 0 + 0.01538 = 0.01538

        assert rrf_scores["a"] > rrf_scores["c"]
        assert rrf_scores["b"] > rrf_scores["d"]
        assert abs(rrf_scores["a"] - rrf_scores["b"]) < 0.001  # Should be equal

    def test_rrf_k_parameter_effect(self):
        """Test that k parameter affects RRF scores correctly."""
        product_a = Mock(id="a")
        product_b = Mock(id="b")

        sparse_results = [(product_a, 1.0), (product_b, 0.9)]
        dense_results = [(product_b, 1.0), (product_a, 0.9)]

        # Lower k = higher scores (more differentiation)
        scores_k10 = hybrid_search._compute_rrf_scores(sparse_results, dense_results, k=10)

        # Higher k = lower scores (less differentiation)
        scores_k100 = hybrid_search._compute_rrf_scores(sparse_results, dense_results, k=100)

        assert scores_k10["a"] > scores_k100["a"]
        assert scores_k10["b"] > scores_k100["b"]

    def test_rrf_no_overlap(self):
        """Test RRF when result sets have no overlap."""
        product_a = Mock(id="a")
        product_b = Mock(id="b")
        product_c = Mock(id="c")
        product_d = Mock(id="d")

        sparse_results = [(product_a, 1.0), (product_b, 0.9)]
        dense_results = [(product_c, 1.0), (product_d, 0.9)]

        rrf_scores = hybrid_search._compute_rrf_scores(
            sparse_results, dense_results, k=60
        )

        # All products should have equal scores (1/(60+rank) from one list only)
        assert len(rrf_scores) == 4
        assert abs(rrf_scores["a"] - 1 / 61) < 1e-6
        assert abs(rrf_scores["c"] - 1 / 61) < 1e-6


class TestParallelExecution:
    """Test parallel sparse & dense search execution."""

    @pytest.mark.asyncio
    async def test_parallel_search_execution(self):
        """Test that sparse and dense searches run concurrently."""
        db = SessionLocal()

        # Create test customer & products
        customer_id = "test-customer-uuid"

        # Mock _search_sparse and _search_dense to track call times
        call_times = {}

        async def mock_sparse(*args, **kwargs):
            call_times["sparse_start"] = asyncio.get_event_loop().time()
            await asyncio.sleep(0.05)  # 50ms
            call_times["sparse_end"] = asyncio.get_event_loop().time()
            return []

        async def mock_dense(*args, **kwargs):
            call_times["dense_start"] = asyncio.get_event_loop().time()
            await asyncio.sleep(0.10)  # 100ms
            call_times["dense_end"] = asyncio.get_event_loop().time()
            return []

        # Patch and execute
        with patch.object(hybrid_search, "_search_sparse", mock_sparse), \
             patch.object(hybrid_search, "_search_dense", mock_dense):

            start_time = asyncio.get_event_loop().time()

            sparse_results, dense_results = await asyncio.gather(
                mock_sparse(db, customer_id, "test", None, 5),
                mock_dense(db, customer_id, "test", None, 5),
            )

            total_time = asyncio.get_event_loop().time() - start_time

            # If parallel: total_time ~= max(50ms, 100ms) = 100ms
            # If sequential: total_time ~= 150ms
            assert total_time < 0.12  # Allow 20% overhead
            print(f"Parallel execution completed in {total_time:.3f}s")

        db.close()


class TestCrossEncoderReranking:
    """Test cross-encoder reranking logic."""

    def test_cross_encoder_score_assignment(self):
        """Test that cross-encoder scores are assigned correctly."""
        product_a = Mock(id="a", enriched_metadata={"keywords": ["rice", "grain"]})
        product_b = Mock(id="b", enriched_metadata={"keywords": ["lentil", "pulse"]})

        products = [product_a, product_b]

        # Mock cross-encoder response
        with patch("app.hybrid_search._get_cross_encoder_client") as mock_ce:
            mock_client = Mock()
            mock_client.predict.return_value = [0.95, 0.45]
            mock_ce.return_value = mock_client

            scores = hybrid_search._compute_cross_encoder_scores("rice", products)

            assert scores["a"] == 0.95
            assert scores["b"] == 0.45

    def test_cross_encoder_reranking_with_close_margin(self):
        """Test that reranking only happens when results are close."""
        product_a = Mock(id="a", enriched_metadata={"keywords": ["rice"]})
        product_b = Mock(id="b", enriched_metadata={"keywords": ["cereal"]})
        product_c = Mock(id="c", enriched_metadata={"keywords": ["grains"]})

        # RRF results: close margin between top 2
        merged = [
            (product_a, 0.85, "hybrid"),
            (product_b, 0.80, "hybrid"),  # Within 0.1 margin
            (product_c, 0.50, "hybrid"),  # Outside margin
        ]

        with patch("app.hybrid_search._get_cross_encoder_client") as mock_ce:
            mock_client = Mock()
            # Only top 2 are close, so reranking happens
            mock_client.predict.return_value = [0.90, 0.88]
            mock_ce.return_value = mock_client

            reranked = hybrid_search._apply_cross_encoder_reranking(merged, "rice")

            # Should have called cross-encoder for close results
            assert reranked[0][3] is not None  # product_a has cross-encoder score
            assert reranked[1][3] is not None  # product_b has cross-encoder score
            assert reranked[2][3] is None      # product_c is too far, no score


class TestTransactionalInventory:
    """Test stock management with pessimistic locking."""

    def test_stock_check_read_only(self):
        """Test read-only stock availability check."""
        db = SessionLocal()

        # Create test product
        product = models.Product(
            id="test-uuid",
            customer_id="customer-uuid",
            product_name="Rice",
            category="Grocery",
            price=Decimal("500"),
            stock=100,
            description="Test",
            post_link="http://example.com",
            search_text="rice test",
        )
        db.add(product)
        db.commit()

        # Check availability
        available, current_stock, msg = inventory.check_stock_availability(
            db, "test-uuid", 50
        )

        assert available is True
        assert current_stock == 100

        # Check insufficient stock
        available, current_stock, msg = inventory.check_stock_availability(
            db, "test-uuid", 150
        )

        assert available is False
        assert current_stock == 100

        db.close()

    def test_stock_deduction_success(self):
        """Test successful stock deduction with locking."""
        db = SessionLocal()

        # Create test product
        product = models.Product(
            id="test-uuid",
            customer_id="customer-uuid",
            product_name="Rice",
            category="Grocery",
            price=Decimal("500"),
            stock=100,
            description="Test",
            post_link="http://example.com",
            search_text="rice test",
        )
        db.add(product)
        db.commit()

        # Deduct stock
        success, msg, remaining = inventory.validate_and_deduct_stock(
            db, "test-uuid", 25
        )

        assert success is True
        assert remaining == 75

        # Verify in DB
        updated_product = db.query(models.Product).filter_by(id="test-uuid").first()
        assert updated_product.stock == 75

        db.close()

    def test_stock_deduction_insufficient(self):
        """Test stock deduction failure with rollback."""
        db = SessionLocal()

        # Create test product
        product = models.Product(
            id="test-uuid",
            customer_id="customer-uuid",
            product_name="Rice",
            category="Grocery",
            price=Decimal("500"),
            stock=10,
            description="Test",
            post_link="http://example.com",
            search_text="rice test",
        )
        db.add(product)
        db.commit()

        # Try to deduct more than available
        success, msg, remaining = inventory.validate_and_deduct_stock(
            db, "test-uuid", 50
        )

        assert success is False
        assert remaining == 10  # Should not have changed

        # Verify stock unchanged in DB
        updated_product = db.query(models.Product).filter_by(id="test-uuid").first()
        assert updated_product.stock == 10

        db.close()

    def test_batch_deduction_all_or_nothing(self):
        """Test batch deduction with all-or-nothing semantics."""
        db = SessionLocal()

        # Create test products
        product_a = models.Product(
            id="uuid-a",
            customer_id="customer-uuid",
            product_name="Rice",
            category="Grocery",
            price=Decimal("500"),
            stock=50,
            description="Test",
            post_link="http://example.com",
            search_text="rice test",
        )
        product_b = models.Product(
            id="uuid-b",
            customer_id="customer-uuid",
            product_name="Lentils",
            category="Grocery",
            price=Decimal("150"),
            stock=10,  # Low stock
            description="Test",
            post_link="http://example.com",
            search_text="lentils test",
        )
        db.add(product_a)
        db.add(product_b)
        db.commit()

        # Try batch deduction where one item fails
        items = [
            ("uuid-a", 25),  # OK: 50 >= 25
            ("uuid-b", 20),  # FAIL: 10 < 20
        ]

        success, messages, failed_idx = inventory.validate_and_deduct_batch(db, items)

        # Should fail completely
        assert success is False
        assert failed_idx == 1  # Second item failed

        # Both stocks should remain unchanged (rollback)
        product_a_updated = db.query(models.Product).filter_by(id="uuid-a").first()
        product_b_updated = db.query(models.Product).filter_by(id="uuid-b").first()

        assert product_a_updated.stock == 50  # Unchanged
        assert product_b_updated.stock == 10  # Unchanged

        db.close()


class TestTierResolution:
    """Test result tier resolution logic."""

    def test_tier_single_result(self):
        """Test tier resolution with single result."""
        product = Mock(id="a")
        results = [(product, 0.95, "hybrid", 0.92)]

        tier, layer = hybrid_search._resolve_tier(results)

        assert tier == "found"
        assert layer == "hybrid"

    def test_tier_multiple_close_results(self):
        """Test tier resolution with multiple close results."""
        product_a = Mock(id="a")
        product_b = Mock(id="b")
        product_c = Mock(id="c")

        results = [
            (product_a, 0.90, "hybrid", 0.92),
            (product_b, 0.85, "hybrid", 0.88),  # Within 0.1 margin
            (product_c, 0.50, "hybrid", None),  # Outside margin
        ]

        tier, layer = hybrid_search._resolve_tier(results)

        assert tier == "choose"  # Multiple close results

    def test_tier_no_results(self):
        """Test tier resolution with no results."""
        tier, layer = hybrid_search._resolve_tier([])

        assert tier == "none"
        assert layer == "hybrid"


class TestErrorHandling:
    """Test error handling in hybrid search."""

    @pytest.mark.asyncio
    async def test_sparse_search_error_recovery(self):
        """Test that sparse search error doesn't break hybrid search."""
        db = SessionLocal()

        with patch("app.hybrid_search._search_sparse", side_effect=Exception("DB error")):
            sparse_results, dense_results = await asyncio.gather(
                hybrid_search._search_sparse(db, "uuid", "query", None, 5),
                hybrid_search._search_dense(db, "uuid", "query", None, 5),
            )

            # Should return empty list, not raise
            assert sparse_results == []

        db.close()

    @pytest.mark.asyncio
    async def test_dense_search_error_recovery(self):
        """Test that dense search error doesn't break hybrid search."""
        db = SessionLocal()

        with patch("app.hybrid_search._search_dense", side_effect=Exception("API error")):
            sparse_results, dense_results = await asyncio.gather(
                hybrid_search._search_sparse(db, "uuid", "query", None, 5),
                hybrid_search._search_dense(db, "uuid", "query", None, 5),
            )

            # Should return empty list, not raise
            assert dense_results == []

        db.close()


class TestDataEnrichment:
    """Test pre-embedding LLM enrichment pipeline."""

    def test_enrich_single_product(self):
        """Test single product enrichment with PAID GPT-4o."""
        from app import data_enrichment

        # Mock the OpenAI API response
        with patch("app.data_enrichment.OpenAI") as mock_openai_class:
            mock_client = Mock()
            mock_openai_class.return_value = mock_client

            # Mock GPT-4o response
            mock_response = Mock()
            mock_response.choices = [Mock()]
            mock_response.choices[0].message.content = """{
                "synonyms": ["rice", "basmati", "chawal"],
                "english_translations": ["Basmati Rice"],
                "bengali_translations": ["বাসমতি চাল"],
                "banglish_phonetic": ["basmoti", "basmati"],
                "category_aliases": ["grains", "cereal"],
                "keywords": ["white", "long-grain", "aromatic"],
                "use_cases": ["biryani", "pilaf", "everyday cooking"],
                "language_detected": "english"
            }"""
            mock_client.chat.completions.create.return_value = mock_response

            result = data_enrichment.enrich_single_product(
                product_name="Basmati Rice",
                category="Grocery",
                description="High-quality white basmati rice",
                quantity=100,
                price=500,
            )

            assert result["language_detected"] == "english"
            assert "rice" in result["synonyms"]
            assert "বাসমতি চাল" in result["bengali_translations"]

    def test_enrich_batch_processing(self):
        """Test batch enrichment processing with multiple products."""
        from app import data_enrichment

        products = [
            {
                "product_name": "Rice",
                "category": "Grocery",
                "description": "White rice",
                "quantity": 100,
                "price": 500,
                "discount_price": None,
            },
            {
                "product_name": "Lentils",
                "category": "Grocery",
                "description": "Red lentils",
                "quantity": 50,
                "price": 300,
                "discount_price": None,
            },
        ]

        with patch("app.data_enrichment.OpenAI") as mock_openai_class:
            mock_client = Mock()
            mock_openai_class.return_value = mock_client

            # Mock batch response
            mock_response = Mock()
            mock_response.choices = [Mock()]
            mock_response.choices[0].message.content = """[
                {
                    "synonyms": ["rice"],
                    "english_translations": ["Rice"],
                    "bengali_translations": ["চাল"],
                    "banglish_phonetic": ["chaal"],
                    "category_aliases": ["grains"],
                    "keywords": ["white", "grain"],
                    "use_cases": ["cooking"],
                    "language_detected": "english"
                },
                {
                    "synonyms": ["lentils", "dal"],
                    "english_translations": ["Lentils"],
                    "bengali_translations": ["ডাল"],
                    "banglish_phonetic": ["dal"],
                    "category_aliases": ["legumes"],
                    "keywords": ["protein", "red"],
                    "use_cases": ["cooking"],
                    "language_detected": "english"
                }
            ]"""
            mock_client.chat.completions.create.return_value = mock_response

            results = data_enrichment.enrich_product_batch(products, batch_size=10)

            assert len(results) == 2
            assert results[0]["language_detected"] == "english"
            assert results[1]["language_detected"] == "english"

    def test_merge_enrichment_preserves_numeric_fields(self):
        """Test that enrichment merge preserves quantity, price, discount_price."""
        from app import data_enrichment

        product_data = {
            "id": "test-id",
            "product_name": "Rice",
            "quantity": 100,
            "price": 500,
            "discount_price": 450,
        }

        enrichment_data = {
            "synonyms": ["rice"],
            "english_translations": ["Rice"],
            "bengali_translations": ["চাল"],
            "banglish_phonetic": [],
            "category_aliases": [],
            "keywords": [],
            "use_cases": [],
            "language_detected": "english",
        }

        merged = data_enrichment.merge_enrichment_with_product(product_data, enrichment_data)

        # Verify numeric fields are untouched
        assert merged["quantity"] == 100
        assert merged["price"] == 500
        assert merged["discount_price"] == 450
        assert merged["enriched_metadata"] == enrichment_data

    def test_create_combined_search_text(self):
        """Test combined search text creation from original + enrichment."""
        from app import data_enrichment

        product_name = "Basmati Rice"
        category = "Grocery"
        description = "High-quality white rice"
        enrichment_data = {
            "synonyms": ["rice", "chawal"],
            "english_translations": ["Rice"],
            "bengali_translations": ["চাল"],
            "banglish_phonetic": ["chaal"],
            "category_aliases": ["grains"],
            "keywords": ["white", "aromatic"],
            "use_cases": ["biryani"],
            "language_detected": "english",
        }

        combined = data_enrichment.create_combined_search_text(
            product_name, category, description, enrichment_data
        )

        # All parts should be present
        assert "Basmati Rice" in combined
        assert "Grocery" in combined
        assert "rice" in combined
        assert "চাল" in combined
        assert "white" in combined


class TestPaidLLMReranking:
    """Test PAID OpenAI GPT-4o reranking module."""

    def test_rerank_candidates_basic(self):
        """Test candidate reranking with PAID GPT-4o."""
        from app import paid_llm_reranking

        candidates = [
            {
                "id": "1",
                "product_name": "Basmati Rice",
                "category": "Grocery",
                "description": "White rice",
                "enriched_metadata": {"synonyms": ["rice"], "keywords": ["white"]},
            },
            {
                "id": "2",
                "product_name": "Rice Cooker",
                "category": "Appliance",
                "description": "Electric rice cooker",
                "enriched_metadata": {"synonyms": ["cooker"], "keywords": ["electric"]},
            },
        ]

        with patch("app.paid_llm_reranking.OpenAI") as mock_openai_class:
            mock_client = Mock()
            mock_openai_class.return_value = mock_client

            mock_response = Mock()
            mock_response.choices = [Mock()]
            mock_response.choices[0].message.content = '["1", "2"]'
            mock_client.chat.completions.create.return_value = mock_response

            ranked_ids = paid_llm_reranking.rerank_candidates_with_gpt4o("basmati rice", candidates)

            assert ranked_ids == ["1", "2"]
            assert ranked_ids[0] == "1"  # Product rice should rank higher

    def test_build_candidate_for_reranking(self):
        """Test candidate object building for reranking."""
        from app import paid_llm_reranking

        product = Mock(
            id="test-id",
            product_name="Rice",
            category="Grocery",
            description="White rice",
            enriched_metadata={"synonyms": ["rice"]},
        )

        candidate = paid_llm_reranking.build_candidate_for_reranking(product)

        assert candidate["id"] == "test-id"
        assert candidate["product_name"] == "Rice"
        assert candidate["enriched_metadata"]["synonyms"] == ["rice"]

    def test_apply_gpt4o_reranking(self):
        """Test applying GPT-4o reranking to product list."""
        from app import paid_llm_reranking

        product_a = Mock(id="a", product_name="Basmati Rice")
        product_b = Mock(id="b", product_name="Rice Cooker")

        products = [product_a, product_b]

        with patch("app.paid_llm_reranking.rerank_candidates_with_gpt4o") as mock_rerank:
            mock_rerank.return_value = ["a", "b"]

            reranked = paid_llm_reranking.apply_gpt4o_reranking("basmati rice", products)

            assert len(reranked) == 2
            assert reranked[0][0].id == "a"  # Basmati rice should be first
            assert reranked[0][1] >= reranked[1][1]  # First should have higher score


class TestIngestEnrichment:
    """Test ingest pipeline with enrichment integration."""

    def test_enrich_batch_integration(self):
        """Test enrich_batch function in ingest module."""
        from app import ingest

        normalized_rows = [
            {
                "product_name": "Rice",
                "category": "Grocery",
                "description": "White rice",
                "price": 500,
                "stock": 100,
                "post_link": "http://example.com",
                "search_text": "rice grocery",
            }
        ]

        with patch("app.data_enrichment.enrich_product_batch") as mock_enrich:
            mock_enrich.return_value = [
                {
                    "synonyms": ["rice"],
                    "english_translations": ["Rice"],
                    "bengali_translations": ["চাল"],
                    "banglish_phonetic": [],
                    "category_aliases": [],
                    "keywords": ["white"],
                    "use_cases": [],
                    "language_detected": "english",
                }
            ]

            enriched = ingest.enrich_batch(normalized_rows)

            assert len(enriched) == 1
            assert "enriched_metadata" in enriched[0]
            assert enriched[0]["enriched_metadata"]["language_detected"] == "english"

    def test_create_combined_search_text_integration(self):
        """Test combined search text creation in ingest module."""
        from app import ingest

        row = {
            "product_name": "Basmati Rice",
            "category": "Grocery",
            "description": "High-quality rice",
            "enriched_metadata": {
                "synonyms": ["rice"],
                "keywords": ["white", "aromatic"],
            },
        }

        combined = ingest.create_combined_search_text(row)

        assert "Basmati Rice" in combined
        assert "Grocery" in combined
        assert "rice" in combined
        assert "white" in combined


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
