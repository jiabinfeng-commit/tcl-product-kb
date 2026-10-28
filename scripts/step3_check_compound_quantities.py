"""复合量值与上传校验：真实原文量值、未见变体和跨品类正反例。

不调用网络、不写数据库、不下载本地模型、不修改生产索引。
"""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'src'))
from tclkb.config.loader import get_registry
from tclkb.config.schemas import ParameterDef
from tclkb.normalize.values import normalize_value, valid_numeric_evidence
from tclkb.normalize.model import resolve
from tclkb.ingest.uif import Block, BlockKind, ParsedDoc
from tclkb.ingest import uploads, table_candidates as tc


class CompoundQuantityTests(unittest.TestCase):
    def setUp(self):
        self.cat = get_registry().get('refrigerator')
        self.addCleanup(patch.stopall)
        patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')).start()
        patch('tclkb.storage.pg.connect', side_effect=AssertionError('DB forbidden')).start()

    def test_real_annual_energy_is_energy_per_year_not_power(self):
        for raw, number in [('233.6kW•h/y', 233.6), ('194kW•h/y', 194)]:
            value = normalize_value(raw, self.cat.get_parameter('annual_energy'))
            self.assertEqual((value.value_num, value.value_text), (number, raw))
            self.assertTrue(valid_numeric_evidence(value))

    def test_real_time_basis_is_not_silently_changed(self):
        for key in ['freezing_capacity', 'cooling_capacity']:
            for raw in ['1.5kg/12h', '1kg/12h', '5kg/12h', '11kg/12h']:
                value = normalize_value(raw, self.cat.get_parameter(key))
                self.assertEqual((value.value_num, value.value_text, value.unit), (None, raw, 'kg/12h'))
                self.assertTrue(value.preserved_only)
                self.assertTrue(valid_numeric_evidence(value))

    def test_same_basis_retains_comparable_number(self):
        value = normalize_value('7.2kg/24h', self.cat.get_parameter('freezing_capacity'))
        self.assertEqual((value.value_num, value.value_text), (7.2, '7.2kg/24h'))

    def test_real_acoustic_weighting_survives(self):
        value = normalize_value('38dB(A)', self.cat.get_parameter('noise_level'))
        self.assertEqual((value.value_num, value.value_text), (38, '38dB(A)'))

    def test_unseen_values_aliases_and_independent_field_keys(self):
        pdef = ParameterDef(key='arbitrary_energy', name='测试能量', value_type='number', unit='kWh/年', normalized_unit='kWh/年')
        for raw in ['987.25kW·h/year', '0.81kWh/年', '42 kWh / y']:
            value = normalize_value(raw, pdef)
            self.assertEqual(value.value_text, raw)
            self.assertIsNotNone(value.value_num)
            self.assertTrue(valid_numeric_evidence(value))
        flow = ParameterDef(key='flow', name='流量', value_type='number', unit='L/h', normalized_unit='L/h')
        value = normalize_value('19L/12h', flow)
        self.assertEqual(value.value_text, '19L/12h')
        self.assertIsNone(value.value_num)
        self.assertTrue(valid_numeric_evidence(value))

    def test_invalid_denominator_dimension_and_si_prefix_fail_closed(self):
        pdef = self.cat.get_parameter('freezing_capacity')
        for raw in ['1kg/0h', '1kg/12V', '1kg/12h garbage', '1kg/12h/24h', '1g/12h']:
            self.assertFalse(valid_numeric_evidence(normalize_value(raw, pdef)), raw)
        for raw in ['65mW', '65kW', '65kW•h/y']:
            self.assertFalse(valid_numeric_evidence(normalize_value(raw, get_registry().get('tv').get_parameter('rated_power'))), raw)

    def upload_record(self, key, raw, separate_unit='', label_unit=''):
        name = self.cat.get_parameter(key).name
        if label_unit:
            if key == 'noise_level':
                name = '运行噪音'
            name += '(' + label_unit + ')'
        rows = [['参数', 'BCD-318WF2', '单位'], [name, raw, separate_unit]]
        block = Block(BlockKind.TABLE, '\n'.join(' | '.join(row) for row in rows),
                      header=rows[0], rows=rows[1:])
        doc = ParsedDoc(category_id='refrigerator', blocks=[block], meta={'upload': {'format': '.txt'}})
        section = tc.sections_from_blocks(doc)[0]
        models = {m.normalized: m for m in resolve('BCD-318WF2') if m.category_id == 'refrigerator'}
        candidate = dict(table_id=section.table_id, model_raw='BCD-318WF2', parameter_key=key,
                         model_cell=[0, 1], parameter_cell=[1, 0], value_cell=[1, 1], orientation='model_in_col')
        record = tc.verify_table_candidate(section, candidate, self.cat, list(models.values()))
        if record and tc.validate_record_units(section, record, self.cat):
            return uploads._validated(doc, record, models)
        return None

    def test_upload_accepts_complete_quantity_and_preserves_measurement_basis(self):
        for key, raw in [('annual_energy', '217kW•h/y'), ('freezing_capacity', '8kg/12h'), ('noise_level', '41dB(A)')]:
            record = self.upload_record(key, raw)
            self.assertIsNotNone(record, raw)
            self.assertEqual(record.value_text, raw)
            self.assertIn(raw, record.source_excerpt)
            if key == 'freezing_capacity':
                self.assertIsNone(record.value_num)

    def test_separate_unit_column_still_rejects_incompatible_dimensions(self):
        self.assertIsNone(self.upload_record('annual_energy', '217kW•h/y', 'V'))
        self.assertIsNone(self.upload_record('freezing_capacity', '8', 'kg/12h'))
        record = self.upload_record('freezing_capacity', '8', 'kg/24h')
        self.assertIsNotNone(record)
        self.assertEqual(record.value_num, 8)

    def test_upload_rejects_malformed_units_instead_of_accepting_a_prefix(self):
        for raw in ['8kg/12V', '8kg/0h', '8kg/12h garbage']:
            self.assertIsNone(self.upload_record('freezing_capacity', raw), raw)

    def test_parenthesized_test_basis_and_nested_weighting_cannot_be_lost(self):
        self.assertIsNone(self.upload_record('freezing_capacity', '8', label_unit='kg/12h'))
        self.assertIsNone(self.upload_record('noise_level', '41', label_unit='dB(A)'))
        self.assertIsNotNone(self.upload_record('freezing_capacity', '8', label_unit='kg/24h'))
        record = self.upload_record('freezing_capacity', '8kg/12h', label_unit='kg/12h')
        self.assertIsNotNone(record)
        self.assertEqual((record.value_text, record.value_num), ('8kg/12h', None))
        record = self.upload_record('noise_level', '41dB(A)', label_unit='dB(A)')
        self.assertIsNotNone(record)
        self.assertEqual(record.value_text, '41dB(A)')

    def test_cell_and_explicit_unit_contradiction_is_rejected(self):
        self.assertIsNone(self.upload_record('freezing_capacity', '8kg/24h', 'kg/12h'))
        self.assertIsNone(self.upload_record('freezing_capacity', '8kg/12h', label_unit='kg/24h'))

    def test_standard_units_keep_cross_category_explicit_unit_columns(self):
        for category_id, key, unit in [('air_conditioner', 'cooling_capacity', '匹'),
                                       ('smart_lock', 'battery_life', '个月')]:
            pdef = get_registry().get(category_id).get_parameter(key)
            self.assertTrue(tc._unit_matches_value(unit, '3', pdef), (category_id, unit))


if __name__ == '__main__':
    unittest.main(verbosity=2)
