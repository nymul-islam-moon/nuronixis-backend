"""The Page's products list: one page of product groups, tab counts and the search helpers.

Other modules (the Page's live-products router) read the list through here, not through the repository."""
from __future__ import annotations

from app.modules.catalog.repositories import product_list_repo

list_groups = product_list_repo.list_groups
rows_for_groups = product_list_repo.rows_for_groups
passes_selling = product_list_repo.passes_selling
search_words = product_list_repo.search_words
typed_code = product_list_repo.typed_code
counts = product_list_repo.counts
