"""Isolated authenticated tests for list navigation and account isolation."""
import unittest
from urllib.parse import urlparse, parse_qs
import security_smoke as fixture
from models import Customer, PI, User, db, UserListPreference
from html import unescape
import re
application = fixture.application

class PreferenceTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):fixture.SecuritySmokeTests.setUpClass()
 def setUp(self):
  self.client=application.app.test_client()
  with application.app.app_context():
   db.session.query(UserListPreference).delete();db.session.commit()
  self.signin('admin-test')
 def signin(self,name,client=None):
  client=client or self.client
  with application.app.app_context():
   user=User.query.filter_by(username=name).one();uid,version=user.id,user.auth_version
  with client.session_transaction() as s:s.clear();s['user_id']=uid;s['auth_version']=version
 def path(self,endpoint):
  with application.app.test_request_context():return fixture.application.url_for(endpoint)
 def test_all_lists_start_fresh_and_clear(self):
  cases={'customer_list':{'search':'synthetic','country':'Brazil','department':'1','has_contact':'yes','has_notes':'no'},'product_list':{'search':'synthetic','sort':'name','page':'2'},'pi_list':{'country':'Brazil','department':'1'},'procurement_select':{'order_status':['pending','partial']},'packing_list_index':{'status':'draft'},'fees_report':{'profit_status':'incomplete_cost'},'sales_stats':{'sp':'Alice'},'audit_logs':{'entity_type':'payment','page':'2'},'finance_reconciliation':{'tab':'expense','month':'','status':'unpaid'}}
  for endpoint,args in cases.items():
   with self.subTest(endpoint=endpoint):
    path=self.path(endpoint)
    self.assertEqual(self.client.get(path,query_string=args).status_code,200)
    self.assertEqual(self.client.get(path).status_code,200)
    with application.app.app_context():
     self.assertEqual(UserListPreference.query.count(),0)
    self.assertEqual(self.client.get(path+'?clear_filters=1',follow_redirects=True).status_code,200)
    self.assertEqual(self.client.get(path).status_code,200)
 def test_customer_contact_and_notes_filters_combine_with_country(self):
  country = '墨西哥'
  names = {'both': 'Presence Both', 'legacy': 'Presence Legacy',
           'notes': 'Presence Notes', 'empty': 'Presence Empty', 'outside': 'Presence Outside'}
  with application.app.app_context():
   db.session.add_all([
       Customer(name=names['both'], country=country, salesperson='Alice',
                contacts=[{'name': 'Contact with only a name'}], notes='客户备注'),
       Customer(name=names['legacy'], country=country, salesperson='Alice', email='legacy@example.test'),
       Customer(name=names['notes'], country=country, salesperson='Alice', notes='有备注'),
       Customer(name=names['empty'], country=country, salesperson='Alice',
                contacts=[], contact_person='Stale legacy name', notes=' \r\n\t\u3000'),
       Customer(name=names['outside'], country='巴西', salesperson='Alice',
                contacts=[{'name': 'Other country contact'}], notes='有备注'),
   ])
   db.session.commit()
  self.signin('alice')
  cases = {('yes', 'yes'): 'both', ('yes', 'no'): 'legacy',
           ('no', 'yes'): 'notes', ('no', 'no'): 'empty'}
  for (contact, notes), expected in cases.items():
   with self.subTest(contact=contact, notes=notes):
    response = self.client.get('/customers', query_string={
        'search': 'Presence', 'country': country, 'has_contact': contact, 'has_notes': notes,
    })
    self.assertEqual(response.status_code, 200)
    self.assertEqual({key for key, name in names.items() if name in response.text}, {expected})
    self.assertIn(f'has_contact={contact}', response.text)
    self.assertIn(f'has_notes={notes}', response.text)

 def test_country_search_across_lists_and_legacy_names(self):
  records = {
      'INDIA': ('印度', 'Alice'),
      'INDONESIA': ('印度尼西亚', 'Alice'),
      'LEGACY-ID': ('Indonesia', 'Alice'),
      'PRIVATE': ('Private test territory', 'Bob'),
  }
  with application.app.app_context():
   for key, (country, salesperson) in records.items():
    customer = Customer(name=f'Country customer {key}', country=country, salesperson=salesperson)
    db.session.add(PI(pi_number=f'PI-COUNTRY-{key}', customer=customer,
                      currency='USD', salesperson=salesperson, received_amount=10, total_amount=10))
   db.session.commit()

  cases = {'印': {'INDIA', 'INDONESIA', 'LEGACY-ID'},
           'indo': {'INDONESIA', 'LEGACY-ID'}, '印尼': {'INDONESIA', 'LEGACY-ID'},
           '印度': {'INDIA'}, '没有该国家': set()}
  paths = ('/customers', '/pi/list', '/procurement', '/packing-lists', '/profit-report')
  for path in paths:
   prefix = 'Country customer ' if path == '/customers' else 'PI-COUNTRY-'
   for term, expected in cases.items():
    with self.subTest(path=path, term=term):
     response = self.client.get(path, query_string={'country': term})
     self.assertEqual(response.status_code, 200)
     self.assertIn('aria-autocomplete="list"', response.text)
     self.assertEqual({key for key in records if f'{prefix}{key}' in response.text}, expected)

  self.signin('alice')
  for path in ('/customers', '/pi/list', '/packing-lists'):
   response = self.client.get(path, query_string={'country': 'Private'})
   self.assertEqual(response.status_code, 200)
   self.assertNotIn('Private test territory', response.text)

 def test_old_preferences_are_ignored_without_mutation(self):
  with application.app.app_context():
   uid=User.query.filter_by(username='admin-test').one().id
   db.session.add(UserListPreference(user_id=uid,endpoint='product_list',parameters={'search':['old']}))
   db.session.commit()
  for client in (self.client,application.app.test_client()):
   self.signin('admin-test',client)
   self.assertEqual(client.get('/products').status_code,200)
   self.assertEqual(client.get('/products?search=next').status_code,200)
  with application.app.app_context():
   self.assertEqual(db.session.get(UserListPreference,(uid,'product_list')).parameters,{'search':['old']})

 def test_customer_detail_filters_are_local(self):
  path='/customers/'+str(fixture.SecuritySmokeTests.alice_customer)
  page=self.client.get(path,query_string={'pi_number':'TEST','return_to':'/customers?search=Alice&page=2'})
  self.assertIn('name="return_to"',page.text)
  self.assertIn('/customers?page=2&amp;search=Alice',page.text)
  self.assertEqual(self.client.get(path).status_code,200)

 def test_pi_editor_return_is_explicit_and_local(self):
  listing=self.client.get('/pi/list?pi_number=TEST&direction=asc&sort=pi_number&page=1')
  for path in ('/pi/create','/pi/%s/edit'%fixture.SecuritySmokeTests.alice_pi):
   link=unescape(re.search('href="('+path+r'\?return_to=[^"]+)"',listing.text).group(1))
   editor=self.client.get(link)
   back=unescape(re.search(r'href="(/pi/list\?[^"]+)"[^>]*><i class="bi bi-arrow-left',editor.text).group(1))
   self.assertEqual(parse_qs(urlparse(back).query),{'pi_number':['TEST'],'direction':['asc'],'sort':['pi_number'],'page':['1']})
   self.assertEqual(self.client.get(back).status_code,200)
   unsafe=self.client.get(path,query_string={'return_to':'https://example.invalid/pi/list?stage=payment'})
   self.assertNotIn('example.invalid',unsafe.text)
   self.assertEqual(self.client.get('/pi/list').status_code,200)

 def test_legacy_procurement_session(self):
  with self.client.session_transaction() as s:s['procurement_filters']={'order_status':'pending,partial','pi_number':'demo'}
  self.assertEqual(self.client.get(self.path('procurement_select')).status_code,200)
