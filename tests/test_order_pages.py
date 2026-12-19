import unittest
from unittest.mock import patch

import security_smoke as fixture
from models import db, Customer, PI


class OrderPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SecuritySmokeTests.setUpClass()
        with fixture.application.app.app_context():
            customer = Customer(name='Pagination Buyer', salesperson='Alice')
            db.session.add(customer)
            db.session.flush()
            for i in range(101):
                db.session.add(PI(pi_number=f'PAGE-{i:03}', customer_id=customer.id,
                                  salesperson='Alice', total_amount=i+1, currency='RMB',
                                  received_amount=1))
            db.session.commit()

    def test_full_totals_sort_and_fresh_navigation(self):
        h = fixture.SecuritySmokeTests()
        h.setUp()
        h.login('admin-test')
        render = fixture.application.render_template
        for path in ('/pi/list', '/procurement', '/packing-lists', '/profit-report'):
            params = dict(customer_name='Pagination Buyer', page=2)
            if path != '/profit-report':
                params.update(sort='pi_number', direction='asc')
            with patch.object(fixture.application, 'render_template', wraps=render) as call:
                response = h.client.get(path, query_string=params)
                self.assertEqual(response.status_code, 200)
                context = call.call_args.kwargs
                self.assertEqual(context['pagination']['total'], 101)
                if path == '/profit-report':
                    self.assertEqual(len(context['pi_list']), 50)
                    self.assertEqual(context['summary']['order_revenue_rmb'], 5151)
                else:
                    self.assertEqual([pi.pi_number for pi in context['pis']],
                                     [f'PAGE-{i:03}' for i in range(50, 100)])
                    self.assertNotIn('page=', context['sort_urls']['pi_number'])
                if path == '/pi/list':
                    self.assertEqual(context['filtered_totals'], {'RMB': 5151})
                background = h.client.get(path, query_string={'page': 1},
                                          headers={'X-Order-Refresh': '1'})
                self.assertEqual(background.status_code, 200)
                self.assertEqual(h.client.get(path).status_code, 200)
                self.assertEqual(call.call_args.kwargs['pagination']['page'], 1)
                h.client.get(context['pagination']['links'][3])
                self.assertEqual(call.call_args.kwargs['pagination']['page'], 3)
                self.assertEqual(call.call_args.kwargs['pagination']['total'], 101)
                h.client.get(path, query_string=dict(params, page=999))
                self.assertEqual(call.call_args.kwargs['pagination']['page'], 3)
