-- Optional clean-up after the AI engine replaced the classic bot pipeline.
-- These tables are no longer read or written; they only hold old cached data.
-- The application does not need this script: run it by hand when convenient.
DROP TABLE IF EXISTS seed_phrases;
DROP TABLE IF EXISTS intent_cache;
DROP TABLE IF EXISTS unrecognized_queries;
