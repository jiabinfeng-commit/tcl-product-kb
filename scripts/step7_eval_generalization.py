#!/usr/bin/env python3
"""Portable read-only source-page extraction evaluation; never calls cloud/PG.

Metrics distinguish wrong observed values from missing fields. This evaluates
rule/table extraction, not the optional GLM prose extraction or full RAG.
"""
from __future__ import annotations
import argparse,hashlib,json,shutil,sys,tempfile,time
from pathlib import Path
from unittest.mock import patch
HERE=Path(__file__).resolve().parent
candidate=HERE.parent
ROOT=candidate if (candidate/'src/tclkb').is_dir() else Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0,str(ROOT/'src'))
from tclkb.ingest import uploads

def score(gold,outputs):
 results={}
 for name,expected in gold.items():
  actual={(r['model_normalized'],r['param_key']):r for r in outputs[name]['records']}
  metrics={'gold':len(expected),'correct':0,'wrong':0,'missing':0,'unscored':0,'mismatches':[],'missing_fields':[]}
  for e in expected:
   r=actual.get((e['model'],e['key']))
   if r is None:metrics['missing']+=1;metrics['missing_fields'].append(e);continue
   value=r.get('value_num') if isinstance(e['value'],(int,float)) else r.get('value_text')
   okay=(abs(value-e['value'])<1e-8 if isinstance(value,(int,float)) and isinstance(e['value'],(int,float)) else value==e['value'])
   okay=okay and r['page']==e['page']
   metrics['correct' if okay else 'wrong']+=1
   if not okay:metrics['mismatches'].append({'expected':e,'actual':{'value':value,'raw':r['value_raw'],'page':r['page']}})
  keys={(e['model'],e['key']) for e in expected}
  metrics['unscored']=sum(k not in keys for k in actual)
  results[name]=metrics
 totals={k:sum(r[k] for r in results.values()) for k in ['gold','correct','wrong','missing','unscored']}
 totals['precision_on_scored_outputs']=totals['correct']/(totals['correct']+totals['wrong']) if totals['correct']+totals['wrong'] else None
 totals['recall_on_selected_fields']=totals['correct']/totals['gold']
 return {'documents':results,'totals':totals}

def main():
 parser=argparse.ArgumentParser(description=__doc__)
 default=ROOT/'tests/fixtures/generalization_gold.json'
 parser.add_argument('--gold',type=Path,default=default if default.exists() else HERE/'holdout-gold.json')
 parser.add_argument('--report',type=Path,required=True)
 parser.add_argument('--outputs',type=Path)
 parser.add_argument('--once',action='store_true',help='Refuse to overwrite an existing run, so a new holdout is evaluated only once')
 args=parser.parse_args()
 output_path=args.outputs or args.report.with_name(args.report.stem+'-outputs.json')
 if args.once and (args.report.exists() or output_path.exists()):raise SystemExit('One-time result already exists; do not rerun or overwrite')
 fixture=json.loads(args.gold.read_text());gold=fixture['gold'];outputs={};start=time.time()
 with tempfile.TemporaryDirectory(prefix='tclkb-readonly-eval-') as directory:
  root=Path(directory).resolve()
  with patch.object(uploads,'UPLOAD_ROOT',root),patch('tclkb.serve.llm.chat',side_effect=AssertionError('Cloud forbidden')),patch('tclkb.storage.pg.connect',side_effect=AssertionError('DB forbidden')):
   for name,expected in gold.items():
    source=ROOT/'data/raw/manuals'/name
    checksum=hashlib.sha256(source.read_bytes()).hexdigest()
    frozen=fixture.get('source_sha256',{}).get(name)
    if frozen and checksum!=frozen:raise AssertionError('Frozen source bytes changed: '+name)
    category='air_conditioner' if name.startswith('air_conditioner_') else name.split('_')[0]
    path=root/name;shutil.copyfile(source,path)
    doc=uploads.parse_upload(path,name,category)
    records=uploads.extract_upload(doc,path,category,use_llm=False)
    outputs[name]={'records':[r.to_dict() for r in records],'verified_models':doc.meta['upload'].get('verified_models',[]),'warnings':doc.meta['upload'].get('warnings',[]),'source_sha256':checksum}
    print(name,'observed',len(records),flush=True)
 result=score(gold,outputs);result.update({'fixture_sha256':hashlib.sha256(args.gold.read_bytes()).hexdigest(),'elapsed_seconds':time.time()-start,'mode':'formal rule/table extraction; use_llm=False; no PG/network writes','parser_sha256':{name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in ['src/tclkb/ingest/uploads.py','src/tclkb/extract/line_table.py','src/tclkb/extract/params.py']}})
 for p,obj in [(output_path,outputs),(args.report,result)]:p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(obj,ensure_ascii=False,indent=2))
 print(json.dumps(result['totals'],ensure_ascii=False),flush=True)
 if result['totals']['wrong']:return 1
 return 0
if __name__=='__main__':raise SystemExit(main())
