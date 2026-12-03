"""Tests for app/core/list_query.py. Standard library unittest, in-memory SQLite, no Postgres."""
import unittest

from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, Text, create_engine, event
from sqlalchemy.orm import Session, declarative_base

from app.core.api_response import paginated
from app.core.list_query import (
    MAX_LIMIT, ListParams, list_params, paginate, search, sorted_by,
)

Base = declarative_base()


class Item(Base):
    __tablename__ = "items"
    id = Column(Integer, primary_key=True)
    name = Column(Text)
    note = Column(Text)
    rank = Column(Integer, nullable=True)


SORTS = {"name": Item.name, "rank": Item.rank}


class ListQueryTest(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.counts = []
        event.listen(self.engine, "before_cursor_execute",
                     lambda c, cur, stmt, *a: self.counts.append(stmt) if "count(" in stmt.lower() else None)

    def tearDown(self):
        self.db.close()

    def add(self, n, **kw):
        self.db.add_all([Item(name=f"item {i:03d}", rank=i % 3, **kw) for i in range(n)])
        self.db.commit()

    def q(self):
        return self.db.query(Item)

    # --- list_params -----------------------------------------------------------
    def test_params_strip_the_search_term(self):
        p = list_params(offset=0, limit=20, q="  Foo  ", sort=None, order=None)
        self.assertEqual(p.q, "Foo")

    def test_blank_search_means_no_search(self):
        self.assertIsNone(list_params(offset=0, limit=20, q="   ", sort=None, order=None).q)

    def test_the_page_size_cap_matches_the_ui_choices(self):
        self.assertEqual(MAX_LIMIT, 100)

    # --- search ----------------------------------------------------------------
    def test_search_ignores_case_and_matches_inside_words(self):
        self.db.add_all([Item(name="Red Shirt"), Item(name="blue shirt"), Item(name="Hat")])
        self.db.commit()
        names = sorted(i.name for i in search(self.q(), "SHIRT", Item.name))
        self.assertEqual(names, ["Red Shirt", "blue shirt"])

    def test_search_matches_percent_and_underscore_literally(self):
        self.db.add_all([Item(name="100% cotton"), Item(name="1000 cotton"), Item(name="a_b"), Item(name="axb")])
        self.db.commit()
        self.assertEqual([i.name for i in search(self.q(), "100%", Item.name)], ["100% cotton"])
        self.assertEqual([i.name for i in search(self.q(), "a_b", Item.name)], ["a_b"])

    def test_search_over_several_columns_matches_any(self):
        self.db.add_all([Item(name="alpha", note="x"), Item(name="beta", note="alpha too"), Item(name="gamma", note="z")])
        self.db.commit()
        self.assertEqual(len(search(self.q(), "alpha", Item.name, Item.note).all()), 2)

    def test_empty_search_changes_nothing(self):
        self.add(5)
        self.assertEqual(len(search(self.q(), None, Item.name).all()), 5)

    # --- sorted_by -------------------------------------------------------------
    def test_sort_uses_the_default_and_the_default_direction(self):
        self.add(3)
        rows = sorted_by(self.q(), ListParams(), SORTS, "name", Item.id).all()
        self.assertEqual([r.name for r in rows], ["item 002", "item 001", "item 000"])

    def test_sort_direction_can_be_asked_for(self):
        self.add(3)
        p = ListParams(sort="name", order="asc")
        self.assertEqual([r.name for r in sorted_by(self.q(), p, SORTS, "name", Item.id)][0], "item 000")

    def test_unknown_sort_field_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            sorted_by(self.q(), ListParams(sort="password"), SORTS, "name", Item.id)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertIn("name, rank", ctx.exception.detail)

    def test_nulls_sort_last_either_way(self):
        self.db.add_all([Item(name="a", rank=None), Item(name="b", rank=1), Item(name="c", rank=2)])
        self.db.commit()
        for order in ("asc", "desc"):
            rows = sorted_by(self.q(), ListParams(sort="rank", order=order), SORTS, "name", Item.id).all()
            self.assertEqual(rows[-1].name, "a", order)

    def test_pages_never_repeat_or_skip_rows_with_equal_sort_values(self):
        self.add(25)  # rank only takes 3 values, so many rows tie
        seen = []
        for offset in (0, 10, 20):
            p = ListParams(offset=offset, limit=10, sort="rank")
            rows, _ = paginate(sorted_by(self.q(), p, SORTS, "name", Item.id), p)
            seen += [r.id for r in rows]
        self.assertEqual(len(seen), 25)
        self.assertEqual(len(set(seen)), 25)

    # --- paginate --------------------------------------------------------------
    def test_a_full_page_counts_the_total(self):
        self.add(45)
        rows, total = paginate(self.q().order_by(Item.id), ListParams(offset=0, limit=20))
        self.assertEqual((len(rows), total), (20, 45))
        self.assertEqual(len(self.counts), 1)

    def test_the_last_short_page_needs_no_count(self):
        self.add(45)
        rows, total = paginate(self.q().order_by(Item.id), ListParams(offset=40, limit=20))
        self.assertEqual((len(rows), total), (5, 45))
        self.assertEqual(self.counts, [])

    def test_a_small_table_needs_no_count(self):
        self.add(7)
        rows, total = paginate(self.q().order_by(Item.id), ListParams(limit=20))
        self.assertEqual((len(rows), total), (7, 7))
        self.assertEqual(self.counts, [])

    def test_an_empty_table_needs_no_count(self):
        rows, total = paginate(self.q().order_by(Item.id), ListParams())
        self.assertEqual((rows, total), ([], 0))
        self.assertEqual(self.counts, [])

    def test_a_page_past_the_end_still_reports_the_real_total(self):
        self.add(45)
        rows, total = paginate(self.q().order_by(Item.id), ListParams(offset=100, limit=20))
        self.assertEqual((rows, total), ([], 45))

    def test_an_exact_multiple_of_the_page_size(self):
        self.add(40)
        _, total = paginate(self.q().order_by(Item.id), ListParams(offset=20, limit=20))
        self.assertEqual(total, 40)

    def test_search_and_paging_together(self):
        self.add(30)
        q = search(self.q(), "item 01", Item.name).order_by(Item.id)  # item 010..019
        rows, total = paginate(q, ListParams(limit=5))
        self.assertEqual((len(rows), total), (5, 10))

    def test_the_response_has_the_standard_pagination_block(self):
        self.add(45)
        p = ListParams(offset=20, limit=20)
        rows, total = paginate(self.q().order_by(Item.id), p)
        body = paginated([r.id for r in rows], total, p.offset, p.limit).data
        self.assertEqual(body["pagination"], {"count": 45, "offset": 20, "limit": 20, "has_next": True})


class RouteTest(unittest.TestCase):
    """The query string, validated the way a real request is."""

    @classmethod
    def setUpClass(cls):
        app = FastAPI()

        @app.get("/things")
        def things(p: ListParams = Depends(list_params)):
            return {"offset": p.offset, "limit": p.limit, "q": p.q, "sort": p.sort, "order": p.order}

        cls.client = TestClient(app)

    def get(self, qs=""):
        return self.client.get(f"/things{qs}")

    def test_defaults(self):
        self.assertEqual(self.get().json(),
                         {"offset": 0, "limit": 20, "q": None, "sort": None, "order": None})

    def test_values_are_passed_through_and_the_search_is_trimmed(self):
        r = self.get("?offset=40&limit=50&q=%20shirt%20&sort=name&order=asc").json()
        self.assertEqual(r, {"offset": 40, "limit": 50, "q": "shirt", "sort": "name", "order": "asc"})

    def test_limit_above_the_cap_is_rejected(self):
        self.assertEqual(self.get("?limit=101").status_code, 422)
        self.assertEqual(self.get("?limit=100").status_code, 200)

    def test_zero_limit_and_negative_offset_are_rejected(self):
        self.assertEqual(self.get("?limit=0").status_code, 422)
        self.assertEqual(self.get("?offset=-1").status_code, 422)

    def test_absurd_offset_is_rejected(self):
        self.assertEqual(self.get("?offset=1000000").status_code, 422)

    def test_order_must_be_asc_or_desc(self):
        self.assertEqual(self.get("?order=sideways").status_code, 422)

    def test_a_very_long_search_is_rejected(self):
        self.assertEqual(self.get("?q=" + "a" * 101).status_code, 422)


if __name__ == "__main__":
    unittest.main()
