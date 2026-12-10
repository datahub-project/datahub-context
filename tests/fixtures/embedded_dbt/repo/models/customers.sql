select customer_id, first_name, last_name, customer_lifetime_value
from {{ ref('stg_customers') }}
