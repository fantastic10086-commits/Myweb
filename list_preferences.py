"""Allowlisted URL filters. Only explicit navigation carries list state."""
from flask import request, redirect, url_for

REPORT = {'page', 'salesperson', 'date_from', 'date_to', 'preset'}
FILTERS = {
    'customer_detail': {'pi_number','date_from','date_to','product','amount_min','amount_max'},
    'customer_list': {'search','sort','sp','country','department','deal_min','deal_max','date_from','date_to',
                      'customer_type','source','follow','has_contact','has_notes','page'},
    'product_list': {'search','filter','sort','page'},
    'pi_list': REPORT | {'pi_number','customer_name','country','department','payment_status','order_status','customs_status','freight_forwarder','tracking_no','payment_reference','stage','transition','international_freight','sort','direction'},
    'procurement_select': REPORT | {'pi_number','customer_name','country','order_status','sort','direction'},
    'packing_list_index': REPORT | {'pi_number','customer_name','country','status','sort','direction'},
    'fees_report': REPORT | {'profit_status','customer_name','country'},
    'sales_stats': {'sp','department','date_from','date_to','preset'},
    'audit_logs': {'entity_type','action','page'},
    'finance_reconciliation': {'tab','month','basis','q','salesperson','account','category','status','checked','missing','page'},
}


def register_filter_reset(app):
    @app.before_request
    def clear_list_query():
        if (request.method == 'GET' and request.endpoint in FILTERS
                and request.args.get('clear_filters') == '1'):
            return redirect(url_for(request.endpoint, **(request.view_args or {})))
