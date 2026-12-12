-- title: M2.5+ earthquakes within 1,000 km of Bangkok per year, with the largest
select extract(year from time at time zone 'UTC')::int as year,
       count(*) as events,
       round(max(mag), 1) as max_mag,
       (array_agg(coalesce(place, 'Unknown') order by mag desc, time))[1] as largest_place
from earthquakes
where type = 'earthquake'
  and status <> 'deleted'
  and mag >= 2.5
  and st_dwithin(geom, st_setsrid(st_makepoint(100.5018, 13.7563), 4326)::geography, 1000000)
group by 1
order by 1;
