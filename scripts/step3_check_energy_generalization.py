"""13 original gold + 2 independently annotated new energy pages; zero cloud/PG.

--stage uses proposed per-field parser. --propose-parentheses validates a
configuration-only grammar extension in memory, never modifies project YAML.
"""
from pathlib import Path
import importlib.util,sys,json,time
from unittest.mock import patch
HERE=Path(__file__).resolve().parent
candidate=HERE.parent
ROOT=candidate if (candidate/'src/tclkb').is_dir() else Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0,str(ROOT/'src'))
import pymupdf
from tclkb.config.loader import get_registry
if '--stage' in sys.argv:
 name='tclkb.extract.energy_label_holdout_stage';spec=importlib.util.spec_from_file_location(name,HERE/'energy_label.py');energy=importlib.util.module_from_spec(spec);sys.modules[name]=energy;spec.loader.exec_module(energy)
else:
 from tclkb.extract import energy_label as energy
spec=importlib.util.spec_from_file_location('original_energy_regressions',ROOT/'scripts/step3_check_energy.py');original=importlib.util.module_from_spec(spec);spec.loader.exec_module(original)
registry=get_registry()
if '--propose-parentheses' in sys.argv:
 cat=registry.get('air_conditioner');first=cat.model_patterns[0]
 updated=first.model_copy(update={'regex':first.regex+r'(?:\(([A-Za-z0-9]+)\))?','normalize_order':[1,2,3,4,5]})
 registry._categories['air_conditioner']=cat.model_copy(update={'model_patterns':[updated,*cat.model_patterns[1:]]})
new=[('air_conditioner_KFRd-51LW_D-ME11Bp_B3_.pdf',34,'KFRD51LWDME11BPB3','三级',3.83,5130),('air_conditioner_KFR-80LW_YP1Ca_B1.pdf',16,'KFR80LWYP1CAB1','一级',4.45,8100)]
results=[];start=time.perf_counter()
with patch('tclkb.serve.llm.chat',side_effect=AssertionError('Cloud forbidden')),patch('tclkb.storage.pg.connect',side_effect=AssertionError('DB forbidden')):
 for number,(fn,pg,model,grade,apf,cooling) in enumerate([*original.GOLD,*new]):
  gold={'energy_level':grade,'apf':apf,'cooling_capacity_w':cooling}
  with pymupdf.open(ROOT/'data/raw/manuals'/fn) as pdf:
   records=energy.extract_energy_params(pdf,pg-1)
   assert energy.extract_energy_params(pdf,0,doc_model=model)==[],('cover',fn)
  actual={r.param_key:r for r in records};correct=0;wrong=[];missing=[]
  for key,value in gold.items():
   r=actual.get(key)
   if r is None:missing.append(key);continue
   v=r.value_num if isinstance(value,(int,float)) else r.value_text
   okay=(abs(v-value)<1e-8 if isinstance(v,(int,float)) and isinstance(value,(int,float)) else v==value)
   okay=okay and r.model_normalized==model and r.page==pg and r.source_excerpt and len(r.source_bbox)==4
   if okay:correct+=1
   else:wrong.append({'key':key,'actual':r.to_dict(),'expected':value,'expected_model':model})
  assert not wrong,(fn,wrong)
  if number<len(original.GOLD):assert correct==3 and len(records)==3,('old gold regression',fn,correct,missing)
  row={'filename':fn,'page':pg,'gold_model':model,'correct':correct,'wrong':wrong,'missing':missing,'records':[r.to_dict() for r in records]}
  results.append(row);print(fn,pg,'correct',correct,'missing',missing,flush=True)
 # Preserve ambiguity/conflict regressions while recording the deliberate
 # contract change: bad or missing grade never manufactures a grade and no
 # longer discards separately evidenced APF and rated cooling capacity.
 good=[('整机型号','KFR-72LW/KF21+B1'),('能效等级','1'),('全年能源消耗效率APF','4.52'),('额定制冷量(W)','7330')]
 for name,rows in [('components',[('室内机型号',good[0][1]),*good[1:]]),('multiple_models',[*good,('整机型号','KFR-80LW/RQ2Ea+B1')]),('conflict',[*good,('额定制冷量(W)','8000')]),('not_rated',[*good[:3],('额定中间制冷量(W)','7330')]),('unlabelled',[('说明','KFR-72LW/KF21+B1 1 4.52 7330')])]:
  with original.text_doc(rows) as doc:records=energy.extract_energy_params(doc,0)
  assert records==[],(name,records)
 with original.text_doc([good[0],('能效等级','12'),*good[2:]]) as doc:
  assert energy.extract_energy_params(doc,0)==[],'Explicit invalid grade must reject the page'
 with original.text_doc([good[0],*good[2:]]) as doc:
  records=energy.extract_energy_params(doc,0)
  assert {r.param_key for r in records}=={'apf','cooling_capacity_w'},records
summary={'gold':len(results)*3,'correct':sum(r['correct'] for r in results),'wrong':sum(len(r['wrong']) for r in results),'missing':sum(len(r['missing']) for r in results),'old_gold':len(original.GOLD),'cover_negatives':len(results),'elapsed':time.perf_counter()-start}
print(json.dumps(summary,ensure_ascii=False),flush=True)
(HERE/'energy-generalization-results.json').write_text(json.dumps({'summary':summary,'results':results},ensure_ascii=False,indent=2))
