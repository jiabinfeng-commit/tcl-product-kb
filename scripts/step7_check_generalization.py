#!/usr/bin/env python3
"""Real independent-page regressions for generic geometry and model identity.

No production writes/cloud calls. Four source PDFs remain gitignored project data.
--stage checks proposal modules; default checks installed formal modules.
"""
from __future__ import annotations
import importlib.util,json,shutil,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
HERE=Path(__file__).resolve().parent
candidate=HERE.parent
ROOT=candidate if (candidate/'src/tclkb').is_dir() else Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0,str(ROOT/'src'))
STAGE='--stage' in sys.argv
if STAGE:sys.argv.remove('--stage')
import pymupdf
from tclkb.ingest import uploads
from tclkb.ingest.uif import ParsedDoc,Block,BlockKind
from tclkb.extract import line_table
from tclkb.config.loader import get_registry

class GeneralizationTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.patchers=[]
  if STAGE:
   import yaml
   from tclkb.config.schemas import CategoryDef
   name='tclkb.extract.line_table_generalization_stage'
   spec=importlib.util.spec_from_file_location(name,HERE/'line_table.py')
   mod=importlib.util.module_from_spec(spec);sys.modules[name]=mod;spec.loader.exec_module(mod)
   cls.patchers.append(patch.object(line_table,'extract_line_tables',mod.extract_line_tables))
   cls.patchers.append(patch.object(line_table,'_page_lines',mod._page_lines))
   ns=dict(vars(uploads));exec((HERE/'verified_models_function.py').read_text(),ns)
   cls.patchers.append(patch.object(uploads,'_verified_models',ns['_verified_models']))
   registry=get_registry();cls.patchers.append(patch.dict(registry._categories,{'monitor':CategoryDef(**yaml.safe_load((HERE/'monitor.yaml').read_text()))}))
  cls.patchers.extend([patch('tclkb.serve.llm.chat',side_effect=AssertionError('Cloud forbidden')),
                       patch('tclkb.storage.pg.connect',side_effect=AssertionError('DB forbidden'))])
  for p in cls.patchers:p.start()
  cls.temp=tempfile.TemporaryDirectory(prefix='tclkb-generic-regression-')
  cls.directory=Path(cls.temp.name).resolve()
  cls.patchers.append(patch.object(uploads,'UPLOAD_ROOT',cls.directory));cls.patchers[-1].start()
  cls.docs={}
  cases=[('tv_L50V8500A-3D_L55V8500A-3D_L65V8500A-3D.pdf','tv'),('monitor_PID43P60N.pdf','monitor'),('washer_XQG90-U5.pdf','washer'),('refrigerator_BCD-300TEWBPF1.pdf','refrigerator')]
  for fn,cat in cases:
   path=cls.directory/fn;shutil.copyfile(ROOT/'data/raw/manuals'/fn,path)
   doc=uploads.parse_upload(path,fn,cat)
   records=uploads.extract_upload(doc,path,cat,use_llm=False)
   cls.docs[cat]=(doc,records)
 @classmethod
 def tearDownClass(cls):
  for p in reversed(cls.patchers):p.stop()
  cls.temp.cleanup()
 def test_spaced_single_span_tv_table_has_three_precise_rated_powers(self):
  _,records=self.docs['tv'];actual={r.model_normalized:r for r in records if r.param_key=='rated_power'}
  expected={'L50V8500A3D':130,'L55V8500A3D':180,'L65V8500A3D':250}
  self.assertEqual(set(actual),set(expected))
  for model,value in expected.items():
   r=actual[model];self.assertEqual((r.value_num,r.page),(value,17));self.assertIn(r.value_raw,r.source_excerpt)
 def test_monitor_complete_pid_models_keep_size_and_source_values(self):
  doc,records=self.docs['monitor'];expected={f'PID{size}P60N':size for size in [43,55,65,75,85]}
  self.assertTrue(set(expected)<={m['normalized'] for m in doc.meta['upload']['verified_models']})
  actual={r.model_normalized:r for r in records if r.param_key=='screen_size'}
  for m,size in expected.items():self.assertEqual((actual[m].value_num,actual[m].page),(size,24))
  self.assertEqual(actual['PID55P60N'].value_num,55)
 def test_standards_references_are_excluded_but_product_t_models_remain(self):
  doc,_=self.docs['washer'];names={m.normalized for m in uploads._verified_models(doc,'washer')}
  self.assertTrue(names.isdisjoint({'T4288','T11364','T26572'}))
  self.assertTrue({'XQG90U5','XQG100U500BH','XQG120U5'}<=names)
  simple=ParsedDoc(category_id='washer',blocks=[Block(BlockKind.PARAGRAPH,'洗衣机 型号：T10\n执行标准 GB/T4288-2008')],meta={'upload':{'format':'.txt','category_explicit':True}})
  self.assertEqual({m.normalized for m in uploads._verified_models(simple,'washer')},{'T10'})
 def test_single_model_comma_climate_is_preserved_completely(self):
  _,records=self.docs['refrigerator'];actual=[r for r in records if r.param_key=='climate_type']
  self.assertGreaterEqual(len(actual),3)
  for r in actual:self.assertEqual((r.value_raw,r.value_text,r.page),('SN,N,ST,T','SN,N,ST,T',11))
 def test_character_split_keeps_normal_single_space_prose(self):
  with pymupdf.open() as pdf:
   page=pdf.new_page();page.insert_text((40,60),'Ordinary single space prose',fontsize=12)
   page.insert_text((40,100),'Model      Power      Voltage',fontsize=12)
   lines=line_table._page_lines(page)
  texts=[t[0] for t in lines]
  self.assertIn('Ordinary single space prose',texts)
  self.assertTrue({'Model','Power','Voltage'}<=set(texts))

if __name__=='__main__':unittest.main(verbosity=2)
