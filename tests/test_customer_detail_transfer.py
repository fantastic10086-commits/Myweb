import unittest

import security_smoke as fixture
from models import Customer, PI, Salesperson, db
from receipt_ownership import PIHandover


class DetailTransferTests(unittest.TestCase):
    def test_admin_transfer_and_return_to_detail(self):
        fixture.SecuritySmokeTests.setUpClass()
        helper = fixture.SecuritySmokeTests()
        helper.setUp()
        client = helper.client
        path = f'/customers/{helper.alice_customer}'
        helper.login('alice')
        self.assertNotIn('reassignModal', client.get(path).get_data(as_text=True))
        client.post(path + '/reassign', data={'salesperson': 'Bob', 'csrf_token': helper.token()})
        with fixture.application.app.app_context():
            self.assertEqual(db.session.get(Customer, helper.alice_customer).salesperson, 'Alice')
            if not Salesperson.query.filter_by(name='Bob').first():
                db.session.add(Salesperson(name='Bob'))
                db.session.commit()
        helper.login('admin-test')
        html = client.get(path).get_data(as_text=True)
        self.assertIn(f'data-reassign-url="{path}/reassign"', html)
        self.assertIn('name="from_detail" value="1"', html)
        self.assertIn('<option value="Bob">', html)
        self.assertEqual(html.count('id="reassignModal"'), 1)
        listing = client.get('/customers').get_data(as_text=True)
        self.assertIn('id="reassignModal"', listing)
        self.assertNotIn('name="from_detail"', listing)
        response = client.post(path + '/reassign', data={
            'salesperson': 'Bob', 'csrf_token': helper.token(), 'from_detail': '1',
            'return_to': '/customers?page=2'})
        self.assertTrue(response.location.startswith(path + '?'))
        self.assertIn('data-salesperson="Bob"', client.get(response.location).get_data(as_text=True))
        with fixture.application.app.app_context():
            self.assertEqual(db.session.get(PI, helper.alice_pi).salesperson, 'Bob')
            self.assertEqual(PIHandover.query.one().previous, 'Alice')
