with geolocation as (
    select
        geolocation_zip_code_prefix as zip_code_prefix,
        geolocation_lat as latitude,
        geolocation_lng as longitude,
        geolocation_lat between -90 and 90
            and geolocation_lng between -180 and 180 as valid_coordinates
    from {{ source('olist_raw', 'geolocation') }}
),

coordinates_by_prefix as (
    select
        zip_code_prefix,
        median(latitude) filter (where valid_coordinates) as latitude,
        median(longitude) filter (where valid_coordinates) as longitude
    from geolocation
    group by zip_code_prefix
),

postal_prefixes as (
    select zip_code_prefix from coordinates_by_prefix
    union
    select customer_zip_code_prefix from {{ source('olist_raw', 'customers') }}
    union
    select seller_zip_code_prefix from {{ source('olist_raw', 'sellers') }}
)

select
    prefixes.zip_code_prefix,
    coordinates.latitude,
    coordinates.longitude
from postal_prefixes as prefixes
left join coordinates_by_prefix as coordinates using (zip_code_prefix)
where prefixes.zip_code_prefix is not null
