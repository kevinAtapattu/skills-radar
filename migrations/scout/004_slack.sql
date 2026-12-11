-- SKILLS-133092 Slack digests and approvals (spec §6.9, §6.10).

-- One brief and one deep dive per topic and run, so concurrent workers can't store two
-- (radar.scout.brief inserts with `on conflict do nothing`). Older duplicates keep the first.
delete from briefs b using briefs first
where b.topic_id = first.topic_id and b.run_id = first.run_id and b.kind = first.kind
  and b.brief_id > first.brief_id;
create unique index briefs_topic_run_kind_key on briefs (topic_id, run_id, kind);

-- Which digest a send belongs to. 'course' rows carry a topic (resend rule §6.9); 'security'
-- rows carry an advisory (advisory_id, payload) or an "in the news" security topic.
alter table sends add column kind text not null default 'course'
    check (kind in ('course', 'security'));
update sends set kind = 'security' where advisory_id is not null;
create index sends_topic_idx on sends (topic_id);

-- Button clicks are read per send (latest click wins, first approve queues a deep dive).
create index decisions_send_idx on decisions (send_id);
