import json
import tempfile
import unittest
from pathlib import Path
from tools.import_bank import install
from PIL import Image


class ImportBankTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pkg = self.root/'in'; self.pkg.mkdir()
        (self.pkg/'rights.txt').write_text('Synthetic integration test only.')
        self.manifest={'schema':1,'category':'ABM','format':'standard','source':'Fixture only',
                       'edition':'test','rights':'Synthetic','rights_file':'rights.txt','files':['q.json']}
        (self.pkg/'manifest.json').write_text(json.dumps(self.manifest))
        self.rows=[dict(ticket=t,number=n,question=f'Fixture {t}.{n}',options=['left','right'],correct=0,topics=['test'],explanation='Synthetic test only',image=None) for t in range(1,41) for n in range(1,21)]
        self.rows[0]['image']='p.png'
        Image.new('RGB',(22,20),'white').save(self.pkg/'p.png')
        self.out=self.root/'pdd_content'

    def write(self):
        (self.pkg/'q.json').write_text(json.dumps(self.rows))

    def test_check_then_install_800(self):
        self.write(); meta=install(self.pkg,self.out,True)
        self.assertFalse(self.out.exists()); self.assertEqual(meta['image_questions'],1)
        install(self.pkg,self.out)
        rows=json.loads((self.out/'questions.json').read_text())
        self.assertEqual(len(rows),800)
        self.assertTrue((self.root/rows[0]['image']).exists())
        self.assertEqual(rows[-1]['id'],'t40q20')

    def test_reject_duplicate_and_keep_previous(self):
        self.write(); install(self.pkg,self.out)
        old=(self.out/'questions.json').read_bytes()
        self.rows[-1]=self.rows[-2]; self.write()
        with self.assertRaises(ValueError): install(self.pkg,self.out)
        self.assertEqual((self.out/'questions.json').read_bytes(),old)

    def test_reject_invalid_image_and_escape(self):
        for invalid in ['../bad.png','https://invalid.invalid/p.png','p.png']:
            self.rows[0]['image']=invalid; self.write(); (self.pkg/'p.png').write_text('bogus')
            with self.assertRaises((ValueError,OSError)): install(self.pkg,self.out,True)
        self.assertFalse(self.out.exists())

    def test_wrong_option_type_and_bad_index(self):
        for bad in [True,-1,2]:
            self.rows[0]['correct']=bad; self.write()
            with self.assertRaises(ValueError):install(self.pkg,self.out,True)

if __name__ == '__main__': unittest.main()
