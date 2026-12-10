-- SKILLS-133086 fix round 1: url_norm is no longer unique. A unique URL dropped a GHSA
-- advisory when an HN story linking to it was stored first, and dropped HN reposts with
-- their comments. Every (source, external_id) is now stored; url_norm stays for lookups.
drop index raw_items_url_norm_key;
create index raw_items_url_norm_idx on raw_items (url_norm);
