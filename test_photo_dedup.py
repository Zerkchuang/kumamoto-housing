import copy
import io
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import crawler
from photo_dedup import deduplicate, extract_photos, fingerprint, same_home


def picture(seed):
    rng = random.Random(seed)
    image = Image.new('RGB', (16, 12))
    image.putdata([(rng.randrange(256), rng.randrange(256), rng.randrange(256)) for _ in range(16*12)])
    image=image.resize((320,240))
    data = io.BytesIO(); image.save(data, 'PNG')
    return fingerprint(data.getvalue())


class PhotoDedupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.photos = [picture(12), picture(25)]

    def home(self, pid='1', **changes):
        return dict(property_id='suumo_'+pid, title='住宅', url='https://suumo.jp/chukoikkodate/kumamoto/sc_koshi/nc_'+pid+'/',
                    region='合志市', address='熊本県合志市合生', current_price=30000000,
                    land_area=210, building_area=110, layout='4LDK', build_year='2026年1月',
                    property_type='house', price_basis=crawler.PRICE_BASIS,
                    photo_fingerprints=copy.deepcopy(self.photos), **changes)

    def test_duplicate_prices_and_history_retained(self):
        a,b=self.home(),self.home('2'); b['current_price']=29000000
        rows, report=deduplicate([a,b])
        self.assertEqual(len(rows),1)
        self.assertEqual(report['removed_count'],1)
        self.assertEqual(rows[0]['alternate_listings'][0]['current_price'],29000000)
        self.assertEqual(len(report['photo_records']),2)
        again,_=deduplicate([self.home('2'),self.home()],report)
        self.assertEqual(again[0]['property_id'],'suumo_1')

    def test_single_shared_development_photo_is_insufficient(self):
        a,b=self.home(),self.home('2')
        a['photo_fingerprints']=a['photo_fingerprints'][:1]
        b['photo_fingerprints']=b['photo_fingerprints'][:1]
        self.assertFalse(same_home(a,b))
        a['photo_fingerprints']*=3; b['photo_fingerprints']*=3
        self.assertFalse(same_home(a,b))

    def test_separate_units_and_missing_data_are_retained(self):
        a,b=self.home(),self.home('2')
        for field,value in [('land_area',211),('building_area',111),('layout','3LDK'),('address','熊本県合志市別町')]:
            other=dict(b,**{field:value})
            self.assertFalse(same_home(a,other))
        self.assertFalse(same_home(dict(a,title='1号棟'),dict(b,title='2号棟')))
        self.assertFalse(same_home(dict(a,property_type='condo'),dict(b,property_type='condo')))
        self.assertFalse(same_home(dict(a,land_area=None),b))

    def test_source_gallery_only_and_no_stock_or_plans(self):
        html='<div class="gallery"><img src="https://img01.suumo.com/a.jpg" alt="外観"><img src="https://img01.suumo.com/b.jpg" alt="間取り"></div><div class="recommend"><img src="https://img01.suumo.com/c.jpg"></div>'
        self.assertEqual(extract_photos(html,'https://suumo.jp/home/'),['https://img01.suumo.com/a.jpg'])

    def test_failed_or_missing_photos_do_not_delete(self):
        a,b=self.home(),self.home('2')
        a['photo_fingerprints']=[];b['photo_fingerprints']=[]
        with patch('requests.get',side_effect=AssertionError('no network')):
            rows,report=deduplicate([a,b])
        self.assertEqual(len(rows),2)
        self.assertEqual(report['unverified_count'],2)

    def test_db_hides_duplicate_but_keeps_prices(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(crawler,'DB_NAME',tmp+'/test.db'):
            crawler.init_db(); report={}
            crawler.save([self.home(),self.home('2')],report)
            self.assertEqual(report['property_ids'],['suumo_1'])
            self.assertEqual(len(report['listing_changes']),1)
            with sqlite3.connect(crawler.DB_NAME) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM properties').fetchone()[0],2)
                self.assertEqual(db.execute('SELECT count(*) FROM price_history').fetchone()[0],2)
                self.assertEqual(db.execute("SELECT status FROM properties WHERE property_id='suumo_2'").fetchone()[0],'duplicate')


if __name__=='__main__':
    unittest.main()
