"""Configured unit aliases must not reject correct units or erase scale."""
from pathlib import Path
import sys,unittest
ROOT=Path(__file__).resolve().parents[1]
if not (ROOT/'src/tclkb').is_dir():ROOT=Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0,str(ROOT/'src'))
from tclkb.config.loader import get_registry
from tclkb.normalize.values import normalize_value
class UnitTargetTests(unittest.TestCase):
 def test_real_fridge_capacity_and_current_units(self):
  cat=get_registry().get('refrigerator')
  for key,raw,value,unit in [('fridge_volume','146L',146,'l'),('freezer_volume','88L',88,'l'),('rated_current','1.10A',1.1,'a')]:
   with self.subTest(raw=raw):
    v=normalize_value(raw,cat.get_parameter(key))
    self.assertEqual((v.value_num,v.unit),(value,unit));self.assertFalse(v.warnings)
 def test_implicit_and_explicit_units_have_one_comparison_identity(self):
  p=get_registry().get('refrigerator').get_parameter('fridge_volume')
  values=[normalize_value(raw,p) for raw in ['146','146L','146 l','146升']]
  self.assertEqual(len({(v.value_num,v.value_text,v.unit) for v in values}),1)
 def test_multiplication_accepts_equivalent_configured_unit(self):
  p=get_registry().get('refrigerator').get_parameter('rated_current')
  v=normalize_value('2*3A',p);self.assertEqual((v.value_num,v.unit),(6,'a'))
  self.assertFalse(any('不一致' in w for w in v.warnings))
 def test_range_preserves_whole_value_without_false_unit_conflict(self):
  p=get_registry().get('refrigerator').get_parameter('fridge_volume')
  v=normalize_value('100-200L',p);self.assertIsNone(v.value_num);self.assertIn('100-200L',v.value_text)
  self.assertFalse(any('不一致' in w for w in v.warnings))
 def test_different_dimension_and_unimplemented_si_prefix_still_rejected(self):
  p=get_registry().get('tv').get_parameter('rated_power')
  for raw in ['65V','65 L','65mW','65kW','2*65A','100-200L']:
   with self.subTest(raw=raw):self.assertTrue(any('不一致' in w or '未知单位' in w for w in normalize_value(raw,p).warnings))
if __name__=='__main__':unittest.main(verbosity=2)
