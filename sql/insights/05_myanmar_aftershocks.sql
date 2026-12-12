-- title: M2.5+ aftershocks within 300 km of the 2025-03-28 Myanmar mainshock, per week for 90 days
-- The mainshock is looked up, not hardcoded: the largest M7.5+ earthquake on 2025-03-28 06:00-07:00 UTC.
with mainshock as (
    select event_id, time, geom
    from earthquakes
    where type = 'earthquake'
      and status <> 'deleted'
      and mag >= 7.5
      and time >= '2025-03-28 06:00:00+00'
      and time < '2025-03-28 07:00:00+00'
    order by mag desc, time, event_id
    limit 1
),
aftershocks as (
    select floor(extract(epoch from a.time - m.time) / (7 * 86400))::int + 1 as week
    from earthquakes a
    join mainshock m on a.time > m.time and a.time <= m.time + interval '90 days'
    where a.type = 'earthquake'
      and a.status <> 'deleted'
      and a.mag >= 2.5
      and st_dwithin(a.geom, m.geom, 300000)
)
select w.week,
       format('%s–%s', (w.week - 1) * 7, least(w.week * 7, 90)) as days_after,
       count(a.week) as aftershocks
from mainshock
cross join generate_series(1, 13) as w (week)  -- 90 days = 12 full weeks + 6 days
left join aftershocks a on a.week = w.week
group by w.week
order by w.week;
