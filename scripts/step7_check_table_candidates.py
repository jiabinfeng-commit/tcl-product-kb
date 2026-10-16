"""Independent cell-binding acceptance cases. No cloud, DB or model download."""
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
if not (PROJECT/'src/tclkb').is_dir():
    PROJECT = Path('/Users/fengjiabin/PycharmProjects/tcl-product-kb')
sys.path.insert(0, str(PROJECT / 'src'))
from tclkb.config.loader import get_registry
from tclkb.ingest.uif import Block, BlockKind, ParsedDoc
from tclkb.extract.table import Cell, Table
from tclkb.extract.params import ParamRecord

if '--formal' in sys.argv or (Path(__file__).resolve().parents[1]/'src/tclkb').is_dir():
    if '--formal' in sys.argv:sys.argv.remove('--formal')
    from tclkb.ingest import table_candidates as subject
else:
    name = 'tclkb.ingest.table_candidates_review'
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name('table_candidates.py'))
    subject = importlib.util.module_from_spec(spec)
    sys.modules[name] = subject; spec.loader.exec_module(subject)


class TableCandidateTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch('socket.socket.connect', side_effect=AssertionError('No network')).start()
        patch('tclkb.storage.pg.connect', side_effect=AssertionError('No database')).start()
        patch('tclkb.serve.llm.chat', side_effect=AssertionError('No cloud calls')).start()
        self.category = get_registry().get('tv')
        self.models = ['65C655', '75C655', '85C655', '98C655']

    def grid(self, rows, *, merged=False, page=None, order=7):
        text = '\n'.join(' | '.join(row) for row in rows)
        block = Block(BlockKind.TABLE, text, order=order, page=page,
                      header=rows[0], rows=rows[1:], meta={'merged_cells':merged})
        doc = ParsedDoc(blocks=[block])
        return subject.sections_from_blocks(doc)[0], doc

    def row(self, section, model='85C655', key='refresh_rate', mc=(0,1), pc=(1,0),
            vc=(1,1), orientation='model_in_col', **extra):
        return dict(table_id=section.table_id, model_raw=model, parameter_key=key,
                    model_cell=list(mc), parameter_cell=list(pc), value_cell=list(vc),
                    orientation=orientation, **extra)

    def verify(self, section, row):
        return subject.verify_table_candidate(section, row, self.category, self.models)

    def native(self, cells, *, page=9):
        native = Table(page, len(cells), len(cells), [], [], source='native_fragments',
                       cells=[Cell(row,col,*bbox,text) for row,col,text,bbox in cells])
        return subject.section_from_table(native, 'native-9', source_text='\n'.join(cell[2] for cell in cells))

    def test_column_models_non_first_header_and_reordered_fields(self):
        section, _doc = self.grid([['说明与规格','',''], ['参数','65C655','85C655'],
                ['音响功率','20W','60W'], ['刷新率','120Hz','144Hz']], page=11)
        row = self.row(section, mc=(1,2), pc=(3,0), vc=(3,2))
        record = self.verify(section, row)
        self.assertIsNotNone(record)
        self.assertEqual((record.model_raw,record.param_raw,record.value_raw,record.page,record.row,record.col),
                         ('85C655','刷新率','144Hz',11,3,2))
        self.assertEqual(record.table_source, 'upload_cloud_table')
        self.assertIn('144Hz', record.source_excerpt)

    def test_row_models_header_interior_column_and_non_first_row(self):
        section, _doc = self.grid([['规格表','','',''], ['编号','刷新率','型号','音响功率'],
                ['一','120Hz','65C655','20W'], ['二','144Hz','85C655','60W']])
        record = self.verify(section, self.row(section, mc=(3,2), pc=(1,1), vc=(3,1), orientation='model_in_row'))
        self.assertIsNotNone(record)
        self.assertEqual(record.value_raw, '144Hz')

    def test_same_value_in_another_product_row_does_not_prove_ownership(self):
        section, _doc = self.grid([['型号','刷新率'], ['65C655','120Hz'], ['85C655','120Hz']])
        wrong = self.row(section, model='65C655', mc=(1,0), pc=(0,1), vc=(2,1), orientation='model_in_row')
        self.assertIsNone(self.verify(section, wrong))

    def test_same_value_in_another_product_column_does_not_prove_ownership(self):
        section, _doc = self.grid([['参数','65C655','85C655'], ['刷新率','120Hz','120Hz']])
        self.assertIsNone(self.verify(section, self.row(section, model='65C655', mc=(0,1), pc=(1,0), vc=(1,2))))

    def test_wrong_field_cell_with_a_real_value_is_rejected(self):
        section, _doc = self.grid([['参数','85C655'], ['刷新率','120Hz'], ['音响功率','20W']])
        self.assertIsNone(self.verify(section, self.row(section, pc=(1,0), vc=(2,1))))

    def test_one_label_cell_for_multiple_configured_fields_is_ambiguous(self):
        section, _doc = self.grid([['参数','85C655'], ['音响功率/额定消耗功率','20W']])
        self.assertIsNone(self.verify(section, self.row(section, key='speaker_power')))
        aliases, _doc = self.grid([['参数','85C655'], ['刷新率/屏幕刷新率','120Hz']])
        self.assertIsNotNone(self.verify(aliases, self.row(aliases)))

    def test_repeated_header_groups_use_their_own_models(self):
        section, _doc = self.grid([['参数','65C655','75C655'], ['刷新率','120Hz','144Hz'],
                ['参数','85C655','98C655'], ['刷新率','60Hz','100Hz']])
        good = self.row(section, mc=(2,1), pc=(3,0), vc=(3,1))
        self.assertEqual(self.verify(section, good).value_raw, '60Hz')
        old = self.row(section, model='65C655', mc=(0,1), pc=(3,0), vc=(3,1))
        self.assertIsNone(self.verify(section, old))

    def test_blank_header_in_a_new_group_cannot_inherit_an_old_model(self):
        section, _doc = self.grid([['参数','65C655','75C655'], ['刷新率','120Hz','144Hz'],
                ['参数','85C655',''], ['刷新率','60Hz','100Hz']])
        row = self.row(section, model='75C655', mc=(0,2), pc=(3,0), vc=(3,2))
        self.assertIsNone(self.verify(section, row))

    def test_unknown_complete_grid_header_blocks_old_model_without_creating_a_product(self):
        section, _doc = self.grid([['参数','65C655'], ['音响功率','20W'],
            ['参数','B32F729B'], ['音响功率','45W']])
        borrowed=self.row(section,model='65C655',key='speaker_power',mc=(0,1),pc=(3,0),vc=(3,1))
        self.assertIsNone(self.verify(section,borrowed))
        unknown=self.row(section,model='B32F729B',key='speaker_power',mc=(2,1),pc=(3,0),vc=(3,1))
        self.assertIsNone(self.verify(section,unknown))

    def test_unknown_grid_row_model_is_a_competing_ownership_anchor(self):
        section, _doc = self.grid([['型号','型号','刷新率'], ['65C655','B32F729B','120Hz']])
        row=self.row(section,model='65C655',mc=(1,0),pc=(0,2),vc=(1,2),orientation='model_in_row')
        self.assertIsNone(self.verify(section,row))

    def test_unknown_merged_header_still_blocks_old_ownership_without_becoming_a_candidate(self):
        table=Table(5,4,2,[],[],source='native_grid',cells=[
            Cell(0,1,100,10,190,30,'65C655'),
            Cell(2,0,10,70,190,90,'B32F729B',col_span=2),
            Cell(3,0,10,100,80,120,'音响功率'),Cell(3,1,100,100,190,120,'20W')])
        section=subject.section_from_table(table,'merged-unknown')
        row=self.row(section,model='65C655',key='speaker_power',mc=(0,1),pc=(3,0),vc=(3,1))
        self.assertIsNone(self.verify(section,row))

    def test_explicit_shared_model_cell_is_accepted_without_a_guessed_merge(self):
        section, _doc = self.grid([['参数','65C655 / 75C655'], ['刷新率','120Hz']])
        for model in ('65C655','75C655'):
            self.assertEqual(self.verify(section, self.row(section, model=model)).model_raw, model)

    def test_explicit_model_list_can_contain_an_unknown_complete_token_without_inventing_it(self):
        section, _doc = self.grid([['参数','85C655\nB32F729B'], ['刷新率','120Hz']])
        self.assertIsNotNone(self.verify(section, self.row(section)))
        self.assertIsNone(self.verify(section, self.row(section, model='B32F729B')))
        for content in ('85C655 使用说明 B32F729B', '85C65575C655', '说明85C655'):
            bad, _doc = self.grid([['参数',content], ['刷新率','120Hz']])
            self.assertIsNone(self.verify(bad, self.row(bad)))

    def test_unknown_model_and_model_substring_are_rejected(self):
        for value in ('UNREGISTERED-99','85C6550','说明85C655'):
            with self.subTest(value=value):
                section, _doc = self.grid([['参数',value], ['刷新率','120Hz']])
                self.assertIsNone(self.verify(section, self.row(section)))

    def test_unknown_field_stays_in_prompt_and_original_text_but_not_parameters(self):
        section, doc = self.grid([['参数','85C655'], ['未配置检修批号','UNSEEN_FIELD_KEEP_53'], ['刷新率','120Hz']])
        before = doc.to_dict()
        row = self.row(section, key='refresh_rate', pc=(1,0), vc=(1,1))
        self.assertIsNone(self.verify(section, row))
        self.assertEqual(doc.to_dict(), before)
        self.assertTrue(any(cell['text']=='UNSEEN_FIELD_KEEP_53' for cell in section.to_prompt()['cells']))

    def test_merged_or_ragged_geometry_is_not_filled_with_invented_headers(self):
        section, _doc = self.grid([['参数','85C655'], ['刷新率','120Hz']], merged=True)
        self.assertIsNone(self.verify(section, self.row(section)))
        table = Table(3,2,3,[],[],cells=[Cell(0,1,10,10,50,20,'85C655',col_span=2),
                Cell(1,0,0,30,10,40,'刷新率'), Cell(1,2,50,30,80,40,'120Hz')])
        section = subject.section_from_table(table, 'merged')
        self.assertIsNone(self.verify(section, self.row(section, mc=(0,1), pc=(1,0), vc=(1,2))))

    def test_native_grid_uses_real_row_col_structure_not_fragment_alignment(self):
        table = Table(5,2,2,[],[],source='native_grid', cells=[Cell(0,1,100,10,190,30,'85C655'),
            Cell(1,0,10,50,80,90,'刷新率'), Cell(1,1,100,50,190,90,'120Hz')])
        section = subject.section_from_table(table, 'grid-5')
        self.assertFalse(section.geometry)
        self.assertIsNotNone(self.verify(section, self.row(section)))

    def test_cloud_cannot_replace_or_truncate_the_whole_original_cell(self):
        section, _doc = self.grid([['参数','85C655'], ['音响功率','65 V']])
        base = self.row(section, key='speaker_power')
        self.assertEqual(self.verify(section, base).value_raw, '65 V')
        self.assertIsNone(self.verify(section, dict(base,value_raw='65')))
        self.assertIsNone(self.verify(section, dict(base,parameter_name_raw='刷新率')))

    def test_explicit_unit_column_cannot_be_replaced_by_the_configured_unit(self):
        for unit, valid in [('V',False),('W',True)]:
            with self.subTest(unit=unit):
                section, _doc = self.grid([['参数','单位','85C655'], ['音响功率',unit,'65']])
                row = self.row(section, key='speaker_power', mc=(0,2), pc=(1,0), vc=(1,2))
                record = self.verify(section, row)
                self.assertEqual(record is not None, valid)
                if record:self.assertEqual(record.value_raw, '65')

    def test_unit_in_parameter_header_and_separate_unit_row_are_also_checked(self):
        section, _doc = self.grid([['型号','音响功率(V)'], ['85C655','65']])
        row = self.row(section, key='speaker_power', mc=(1,0), pc=(0,1), vc=(1,1), orientation='model_in_row')
        self.assertIsNone(self.verify(section, row))
        for unit, valid in [('V',False),('W',True)]:
            with self.subTest(unit=unit):
                section, _doc = self.grid([['型号','音响功率'], ['单位',unit], ['85C655','65']])
                row = self.row(section, key='speaker_power', mc=(2,0), pc=(0,1), vc=(2,1), orientation='model_in_row')
                self.assertEqual(self.verify(section, row) is not None, valid)

    def test_rule_record_unit_guard_checks_original_unit_column_and_preserves_valid_watts(self):
        for unit, valid in [('V',False),('W',True)]:
            with self.subTest(unit=unit):
                section, _doc = self.grid([['参数','单位','65C655','85C655'],['音响功率',unit,'65','75']])
                record=ParamRecord(model_raw='65C655',category_id='tv',param_key='speaker_power',
                    param_raw='音响功率',value_raw='65',row=1,col=2)
                self.assertEqual(subject.validate_record_units(section,record,self.category),valid)

    def test_rule_unit_guard_rejects_wrong_origin_partial_value_and_header_unit(self):
        section, _doc = self.grid([['参数','85C655'],['音响功率','65 V']])
        record=ParamRecord(model_raw='85C655',category_id='tv',param_key='speaker_power',
                    param_raw='音响功率',value_raw='65 V',row=1,col=1)
        self.assertFalse(subject.validate_record_units(section,record,self.category))
        record.value_raw='65'
        self.assertFalse(subject.validate_record_units(section,record,self.category))
        record.value_raw='65 V';record.col=99
        self.assertFalse(subject.validate_record_units(section,record,self.category))
        header, _doc = self.grid([['参数','85C655'],['音响功率(V)','65']])
        record.col=1;record.param_raw='音响功率(V)';record.value_raw='65'
        self.assertFalse(subject.validate_record_units(header,record,self.category))

    def test_invalid_coordinates_pages_and_cross_table_claims_are_rejected(self):
        section, _doc = self.grid([['参数','85C655'], ['刷新率','120Hz']], page=5)
        base = self.row(section)
        for changes in ({'table_id':'another'}, {'value_cell':[1,9]}, {'value_cell':[True,1]},
                        {'page':4}, {'category_id':'refrigerator'}, {'orientation':'guess'},
                        {'value_cell':[0,1]}, {'parameter_key':'not_configured'}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.verify(section, dict(base,**changes)))

    def test_malformed_cloud_field_types_abstain_without_raising(self):
        section, _doc=self.grid([['参数','85C655'],['刷新率','120Hz']])
        base=self.row(section)
        for field in ('table_id','model_raw','parameter_key','orientation'):
            for invalid in (['85C655'], {'unexpected':'shape'}, 85, None, ''):
                with self.subTest(field=field,invalid=invalid):
                    self.assertIsNone(self.verify(section,dict(base,**{field:invalid})))

    def test_native_centered_value_uses_bbox_not_whole_page_x0_column_number(self):
        section = self.native([(0,9,'85C655',(110,20,190,32)),
                (8,0,'刷新率',(10,80,65,92)), (8,21,'144Hz',(133,80,167,92))])
        row = self.row(section, mc=(0,9), pc=(8,0), vc=(8,21))
        record = self.verify(section, row)
        self.assertIsNotNone(record)
        self.assertEqual(record.source_bbox, [133.,80.,167.,92.])
        self.assertEqual(record.page, 9)

    def test_native_wrong_column_and_same_value_in_another_row_are_rejected(self):
        section = self.native([(0,1,'65C655',(110,20,190,32)), (0,2,'85C655',(240,20,320,32)),
                (1,0,'刷新率',(10,80,65,92)), (1,8,'120Hz',(133,80,167,92)),
                (1,9,'120Hz',(263,80,297,92)), (2,0,'音响功率',(10,110,70,122)),
                (2,9,'20W',(270,110,290,122))])
        self.assertIsNone(self.verify(section, self.row(section, model='65C655', mc=(0,1), pc=(1,0), vc=(1,9))))
        self.assertIsNone(self.verify(section, self.row(section, mc=(0,2), pc=(1,0), vc=(2,9))))

    def test_native_more_recent_model_header_blocks_cross_group_borrowing(self):
        section = self.native([(0,1,'65C655',(110,20,190,32)), (3,1,'85C655',(110,80,190,92)),
                (4,0,'刷新率',(10,110,65,122)), (4,9,'144Hz',(133,110,167,122))])
        self.assertIsNone(self.verify(section, self.row(section, model='65C655', mc=(0,1), pc=(4,0), vc=(4,9))))
        self.assertIsNotNone(self.verify(section, self.row(section, mc=(3,1), pc=(4,0), vc=(4,9))))

    def test_unknown_native_model_header_blocks_inheritance_from_an_old_known_model(self):
        section=self.native([(0,1,'65C655',(110,20,190,32)),
            (3,1,'B32F729B',(110,80,190,92)),(4,0,'音响功率',(10,110,80,122)),
            (4,9,'20W',(133,110,167,122))])
        borrowed=self.row(section,model='65C655',key='speaker_power',mc=(0,1),pc=(4,0),vc=(4,9))
        self.assertIsNone(self.verify(section,borrowed))

    def test_unknown_native_row_model_prevents_borrowing_from_a_distant_known_model(self):
        section=self.native([(0,8,'刷新率',(250,20,310,32)),
            (4,0,'65C655',(10,80,90,92)), (4,1,'B32F729B',(140,80,220,92)),
            (4,9,'120Hz',(263,80,297,92))])
        borrowed=self.row(section,model='65C655',mc=(4,0),pc=(0,8),vc=(4,9),orientation='model_in_row')
        self.assertIsNone(self.verify(section,borrowed))

    def test_quantities_and_configured_refrigerant_excludes_are_not_unknown_model_headers(self):
        for ordinary in ('20W','120Hz','220V/50Hz','4K','R32'):
            with self.subTest(ordinary=ordinary):
                section=self.native([(0,1,'85C655',(110,20,190,32)),
                    (1,8,ordinary,(133,50,167,62)),(2,0,'刷新率',(10,80,65,92)),
                    (2,9,'144Hz',(133,80,167,92))])
                self.assertIsNotNone(self.verify(section,self.row(section,mc=(0,1),pc=(2,0),vc=(2,9))))

    def test_native_row_model_values_use_nearest_model_and_parameter(self):
        section = self.native([(0,8,'刷新率',(125,20,175,32)), (0,9,'音响功率',(250,20,310,32)),
                (4,1,'85C655',(10,80,90,92)), (4,15,'144Hz',(133,80,167,92)),
                (4,16,'20W',(270,80,290,92))])
        good = self.row(section, mc=(4,1), pc=(0,8), vc=(4,15), orientation='model_in_row')
        self.assertIsNotNone(self.verify(section, good))
        self.assertIsNone(self.verify(section, dict(good,value_cell=[4,16])))

    def test_native_competing_overlapping_header_columns_are_ambiguous(self):
        section = self.native([(0,1,'65C655',(110,20,190,32)), (0,2,'85C655',(145,20,225,32)),
                (1,0,'刷新率',(10,80,65,92)), (1,9,'120Hz',(153,80,187,92))])
        self.assertIsNone(self.verify(section, self.row(section, mc=(0,2), pc=(1,0), vc=(1,9))))


if __name__ == '__main__':
    unittest.main(verbosity=2)
