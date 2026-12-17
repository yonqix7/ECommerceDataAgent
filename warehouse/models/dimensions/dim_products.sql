select
    products.product_id,
    products.product_category_name,
    translations.product_category_name_english
from {{ source('olist_raw', 'products') }} as products
left join {{ source('olist_raw', 'product_category_name_translation') }} as translations
    on products.product_category_name = translations.product_category_name
