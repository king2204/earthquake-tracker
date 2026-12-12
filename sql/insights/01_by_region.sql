-- title: Top 15 regions by number of M2.5+ earthquakes
-- Region = the text after the last ", " in the USGS place ("52 km NNE of Mandalay, Myanmar" -> "Myanmar"),
-- the whole place when it has no comma, 'Unknown' when it is missing. Share is of all events, not the top 15.
select coalesce(nullif(split_part(place, ', ', -1), ''), 'Unknown') as region,
       count(*) as events,
       round(100.0 * count(*) / sum(count(*)) over (), 1) as share_pct
from earthquakes
where type = 'earthquake' and status <> 'deleted' and mag >= 2.5
group by 1
order by events desc, region
limit 15;
