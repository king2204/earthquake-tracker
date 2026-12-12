-- title: Magnitude changes between the first and latest stored revision (events with 2+ revisions)
-- Same scope as the other insights: the event's current magnitude is 2.5+ (a downgrade below 2.5 drops out,
-- just as an upgrade from below 2.5 is never seen, because such events were not stored before).
-- Always returns the 'all' row, with zeros while every event has a single revision (right after a backfill).
with per_event as (
    select event_id,
           count(*) as revisions,
           (array_agg(mag order by updated))[1] as first_mag,
           (array_agg(mag order by updated desc))[1] as latest_mag
    from earthquake_revisions
    group by event_id
)
select case when grouping(e.status) = 1 then 'all' else e.status end as status,
       count(*) as events,
       count(*) filter (where p.first_mag is distinct from p.latest_mag) as mag_changed,
       coalesce(round(100.0 * count(*) filter (where p.first_mag is distinct from p.latest_mag)
                      / nullif(count(*), 0), 1), 0.0) as changed_pct,
       coalesce(round(avg(abs(p.latest_mag - p.first_mag)) filter (where p.first_mag <> p.latest_mag), 2),
                0.00) as avg_abs_change
from per_event p
join earthquakes e on e.event_id = p.event_id
where p.revisions >= 2
  and e.mag >= 2.5
  and e.type = 'earthquake'
  and e.status <> 'deleted'
group by rollup (e.status)
order by grouping(e.status), e.status;
