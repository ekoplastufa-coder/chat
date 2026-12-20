import unittest
import main as f
from unittest.mock import patch, AsyncMock

def m(amount):
    return {'amount': str(amount), 'currency': 'RUB'} if amount is not None else None


def posting(sale, commission, delivery, *, id='1', total=None, price=None, legacy=None, sku=1):
    return {'accrual_id': id, 'accrued_category': 'POSTING', 'total_amount': m(total),
            'posting': {'products': [{'sku': sku, 'quantity': 1,
                'commission': {'sale_amount': m(sale), 'commission': m(commission),
                               'sale_commission': m(legacy), 'sale_price': m(price), 'seller_price': m(price)},
                'delivery': {'total_accrued': m(delivery)}}]}}


def item(amount, id='2'):
    return {'accrual_id': id, 'accrued_category': 'ITEM', 'total_amount': m(amount),
            'item_fees': {'fees': [{'sku': 1, 'fees': [{'accrued': m(amount)}]}]}}


class FinanceTests(unittest.TestCase):
    def run_rows(self, *rows):
        return f.aggregate_finance(rows)[0]

    def test_normal_sale(self):
        a = self.run_rows(posting(10000, -3000, -800, total=6200))
        self.assertEqual((a['sales'], a['commission'], a['logistics'], a['after_ozon']), (10000, 3000, 800, 6200))

    def test_return_and_commission_refund(self):
        a = self.run_rows(posting(10000,-3000,-800), posting(-10000,3000,-400,id='2'))
        self.assertEqual((a['sales'],a['commission'],a['logistics'],a['after_ozon'],a['ozon_pct']), (0,0,1200,-1200,None))

    def test_partial_return(self):
        a = self.run_rows(posting(10000,-3000,-800), posting(-4000,1200,-200,id='2'))
        self.assertEqual((a['sales'],a['commission'],a['logistics'],a['after_ozon']), (6000,1800,1000,3200))

    def test_logistics_reversal(self):
        a = self.run_rows(posting(0,0,-800),posting(0,0,800,id='2'))
        self.assertEqual((a['logistics'],a['after_ozon']), (0,0))

    def test_service_reversal(self):
        a = self.run_rows(item(-500,'1'),item(500,'2'))
        self.assertEqual((a['item_fees'],a['after_ozon']), (0,0))

    def test_zero_sale_does_not_use_price(self):
        a = self.run_rows(posting(0,0,-100,price=10000))
        self.assertEqual((a['sales'],a['after_ozon']), (0,-100))

    def test_missing_sale_does_not_use_price(self):
        row = posting(None,0,-100,price=10000,total=-100)
        a = self.run_rows(row)
        self.assertEqual(a['sales'],0)
        self.assertEqual(f.reconcile_finance([row],[a])['missing_sale_amount_with_price'],1)

    def test_null_sale_commission_uses_commission(self):
        a = self.run_rows(posting(10000,-3000,0,legacy=None))
        self.assertEqual(a['commission'],3000)

    def test_missing_commission_uses_legacy(self):
        a = self.run_rows(posting(10000,None,0,legacy=-3000))
        self.assertEqual(a['commission'],3000)

    def test_zero_actual_commission_is_not_missing(self):
        a = self.run_rows(posting(10000,0,0,legacy=-3000))
        self.assertEqual(a['commission'],0)

    def test_both_commissions_not_added(self):
        row = posting(10000,-2900,-100,total=7000,legacy=-3000)
        a = self.run_rows(row)
        self.assertEqual(a['commission'],2900)
        self.assertEqual(f.reconcile_finance([row],[a])['differing_commission_fields'],1)

    def test_return_only_has_no_percentage(self):
        a = self.run_rows(posting(-10000,3000,-400))
        self.assertEqual((a['sales'],a['after_ozon'],a['ozon_pct']),(-10000,-7400,None))

    def test_separate_non_item_and_gap(self):
        rows = [posting(10000,-3000,-800,total=6200),item(-500),
                {'accrual_id':'3','accrued_category':'NON_ITEM','total_amount':m(100)}]
        a = f.aggregate_finance(rows)
        r = f.reconcile_finance(rows,a)
        self.assertEqual((r['ledger_total_known'],r['sku_after_ozon'],r['unallocated_category_total'],r['posting_item_gap']), (5800,5700,100,0))
        self.assertEqual(r['posting_rows_with_gap'],0)

    def test_missing_and_duplicate_are_reported(self):
        rows = [posting(100,0,0,total=90),posting(100,0,0),item(-1,'2')]
        r = f.reconcile_finance(rows,f.aggregate_finance(rows))
        self.assertEqual(r['duplicate_accrual_ids'],1)
        self.assertEqual(r['missing_fields']['POSTING'],1)
        self.assertEqual(r['posting_rows_with_gap'],1)
        self.assertFalse(r['release_verified'])

    def test_cent_precision(self):
        a = self.run_rows(posting('100.01','-30.01','-0.01'),item('0.02'))
        self.assertEqual(a['after_ozon'],70.01)

    def test_malformed_amount_rejected(self):
        with self.assertRaises(ValueError):
            self.run_rows(posting('not-money',0,0))

    def test_multiple_skus_not_mixed(self):
        rows = [posting(100,-30,-10,total=60,sku=1),posting(50,-10,-5,total=35,sku=2,id='2')]
        a = f.aggregate_finance(rows)
        self.assertEqual([(x['sku'],x['after_ozon']) for x in a],[('1',60),('2',35)])

    def test_container_fees_are_unallocated(self):
        rows = [{'accrual_id':'1','accrued_category':'CONTAINER','total_amount':m(-100)}]
        r = f.reconcile_finance(rows,f.aggregate_finance(rows))
        self.assertEqual(r['unallocated_category_total'],-100)

    def test_bonus_credit_and_reversal(self):
        rows = [posting(10000,-3000,-800,total=6400), posting(-10000,3000,-400,id='2',total=-7600)]
        for row, amount in zip(rows,(200,-200)):
            row['posting']['products'][0]['commission']['bonus'] = m(amount)
        a = f.aggregate_finance(rows)[0]
        self.assertEqual((a['bonus'],a['other'],a['after_ozon'],a['net_quantity']),(0,0,-1200,0))
        self.assertEqual(f.reconcile_finance(rows,[a])['posting_rows_with_gap'],0)

    def test_bonus_single_sale_and_coinvestment_not_doubled(self):
        row = posting(1010,-100,-10,total=950,price=1000)
        row['posting']['products'][0]['commission'].update(bonus=m(50),coinvestment=m(10))
        a = f.aggregate_finance([row])[0]
        self.assertEqual((a['sales'],a['bonus'],a['other'],a['ozon_total'],a['after_ozon']),(1010,50,-50,60,950))
        r = f.reconcile_finance([row],[a])
        self.assertEqual((r['posting_rows_with_gap'],r['sale_amount_component_mismatch']),(0,0))

    def test_logistics_only_not_realized_quantity(self):
        rows = [posting(10000,-3000,-800),posting(0,0,-100,id='2'),posting(-10000,3000,-400,id='3')]
        a = f.aggregate_finance(rows)[0]
        self.assertEqual((a['quantity'],a['net_quantity']),(3,0))

    def test_quantity_multiple_units(self):
        row = posting(20000,-6000,-800)
        row['posting']['products'][0]['quantity']=2
        self.assertEqual(f.aggregate_finance([row])[0]['net_quantity'],2)

    def test_missing_realization_quantity_reported(self):
        row=posting(10000,-3000,-800,total=6200)
        del row['posting']['products'][0]['quantity']
        a=f.aggregate_finance([row])[0]
        self.assertEqual(a['net_quantity'],0)
        self.assertEqual(f.reconcile_finance([row],[a])['missing_realization_quantity'],1)


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sale=posting(1000,-100,-50,total=875)
        sale['posting']['products'][0]['commission']['bonus']=m(25)
        refund=posting(-400,40,10,id='2',total=-350)
        self.rows=[sale,refund,item(-30,'3'),item(15,'4'),{'accrual_id':'5','accrued_category':'NON_ITEM','total_amount':m(-20)}]

    async def attach(self, items):
        for item in items:
            item['offer_id']='fixture-'+item['sku']
        return items

    async def test_finance_endpoint(self):
        with patch.object(f,'finance_period',AsyncMock(return_value=self.rows)), patch.object(f,'attach_offer_ids',self.attach):
            result=await f.finance('2026-01-01','2026-01-02')
        self.assertEqual(result['operations_count'],5)
        self.assertEqual(result['totals']['after_ozon'],510)
        self.assertEqual(result['totals']['bonus'],25)
        self.assertEqual(result['totals']['net_quantity'],0)
        r=result['reconciliation']
        self.assertEqual(r['ledger_total_known'],490)
        self.assertEqual(r['posting_item_gap'],0)
        self.assertEqual(r['posting_rows_with_gap'],0)
        self.assertEqual(r['item_rows_with_gap'],0)

    async def test_raw_endpoint_unchanged(self):
        with patch.object(f,'finance_period',AsyncMock(return_value=self.rows)):
            response=await f.finance('2026-01-01','2026-01-02',True)
        self.assertEqual(response['data'],self.rows)

    async def test_offer_endpoint(self):
        with patch.object(f,'finance_period',AsyncMock(return_value=self.rows)), patch.object(f,'attach_offer_ids',self.attach):
            response=await f.offer('fixture-1','2026-01-01','2026-01-02')
        self.assertEqual(len(response['matches']),1)
        self.assertEqual(response['matches'][0]['after_ozon'],510)


if __name__ == '__main__':
    unittest.main()
