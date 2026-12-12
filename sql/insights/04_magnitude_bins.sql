-- title: M2.5+ earthquakes per 0.5 magnitude bin with cumulative N(≥M); last row: Gutenberg–Richter b-value
-- b-value: Mc by maximum curvature (the most populated 0.1 bin), then the Aki–Utsu maximum-likelihood
-- estimate b = log10(e) / (mean(M) - (Mc - 0.05)) over events with M >= Mc. Magnitudes are rounded to 0.1
-- for this, so each 0.1 bin spans +-0.05 around its value, which is what the Mc - 0.05 term assumes.
with scoped as (
    select mag
    from earthquakes
    where type = 'earthquake' and status <> 'deleted' and mag >= 2.5
),
mc as (
    select round(mag, 1) as mc
    from scoped
    group by 1
    order by count(*) desc, 1 desc  -- a tie goes to the higher, more conservative Mc
    limit 1
),
gutenberg_richter as (
    select mc.mc,
           count(*) as n,
           log(exp(1.0)) / (avg(round(s.mag, 1)) - (mc.mc - 0.05)) as b  -- log() is base 10
    from scoped s
    join mc on round(s.mag, 1) >= mc.mc
    group by mc.mc
),
bins as (
    select (floor(mag * 2) / 2)::numeric(3, 1) as bin_start, count(*) as events
    from scoped
    group by 1
)
select magnitude, events, n_at_least_m
from (
    select bin_start as sort_key,
           format('%s–%s', bin_start, bin_start + 0.5) as magnitude,
           events,
           sum(events) over (order by bin_start desc)::bigint as n_at_least_m
    from bins
    union all
    select 99, format('b = %s (Mc = %s, %s events with M ≥ Mc)', round(b, 2), mc, n), null, null
    from gutenberg_richter
) as summary
order by sort_key;
