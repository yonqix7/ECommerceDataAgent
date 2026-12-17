select cast(day as date) as date_day
from generate_series(date '2018-01-01', date '2018-01-02', interval '1 day') as days(day)
