import sys
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))
from batch_image import parameter_adapter
from batch_image.parameter_adapter import adapt_parameters, parameter_status

class ParameterAdapterTests(unittest.TestCase):
    def test_openai_2k_wide_maps_to_2048x1152_and_omits_defaults(self):
        gateway = {'id': 'gpt-image-2.6-flare', 'capabilities': {
            'size': ['2048x1152'], 'quality': ['high'], 'n': {'min': 1, 'max': 1},
            'output_format': ['png'], 'background': ['transparent']}}
        result = adapt_parameters('gpt-image-2.6-flare', {
            'resolution': '2K', 'ratio': '16:9', 'quality': 'high', 'n': 1,
            'background': 'default', 'output_format': 'png'}, gateway)
        self.assertEqual(result['params']['size'], '2048x1152')
        self.assertNotIn('background', result['params'])
        self.assertIn('background', result['omitted'])

    def test_legacy_minimax_wire_names_require_explicit_gateway_declarations(self):
        gateway = {'id': 'minimax-h3-image', 'capabilities': {
            'image_size': ['2048x2048'], 'aspect_ratio': ['1:1'], 'num_images': {'min': 1, 'max': 1}}}
        result = adapt_parameters('minimax-h3-image', {
            'resolution': '2K', 'ratio': '1:1', 'n': 1}, gateway)
        self.assertEqual(result['params']['image_size'], '2048x2048')
        self.assertEqual(result['params']['aspect_ratio'], '1:1')

    def test_minimax_compatibility_gateway_uses_size_and_n(self):
        gateway = {'id': 'minimax-h3-image', 'capabilities': {'size': ['2720x1536'], 'n': [2]}}
        result = adapt_parameters('minimax-h3-image', {'resolution': '2K', 'ratio': '16:9', 'n': 2}, gateway)
        self.assertEqual(result['params'], {'size': '2720x1536', 'n': 2})

    def test_minimax_native_route_uses_area_and_aspect_ratio(self):
        gateway = {'parameter_protocol': 'minimax-native', 'capabilities': {
            'area': ['2K'], 'aspect_ratio': ['16:9'], 'n': [2], 'output_format': ['png']}}
        result = adapt_parameters('minimax-h3-image',
                                  {'resolution': '2K', 'ratio': '16:9', 'n': 2, 'output_format': 'png'}, gateway)
        self.assertEqual(result['params'], {'area': '2K', 'aspect_ratio': '16:9', 'n': 2, 'output_format': 'png'})
        self.assertEqual(result['display']['pixels'], '2720×1536')

    def test_minimax_official_endpoint_requests_the_decodable_response_mode(self):
        result = adapt_parameters('minimax-h3-image', {}, {'endpoint': 'https://api.minimax.io/v1'})
        self.assertEqual(result['params'], {'response_format': 'b64_json'})

    def test_minimax_inline_png_area_budget_uses_area_tier_when_size_is_automatic(self):
        gateway = {'endpoint': 'https://api.minimax.io/v1'}
        selection = {'resolution': '2K', 'ratio': '4:3', 'n': 5, 'output_format': 'png'}
        result = adapt_parameters('MiniMax-H3-Image', selection, gateway)
        self.assertTrue(all(row['state'] == 'conflict' for row in result['checks']
                            if row['field'] in ('resolution', 'n', 'output_format')))
        result = adapt_parameters('MiniMax-H3-Image', {**selection, 'n': 4}, gateway)
        self.assertEqual(result['params']['n'], 4)

    def test_minimax_inline_jpeg_budget_includes_default_area_and_format(self):
        gateway = {'endpoint': 'https://api.minimax.io/v1'}
        result = adapt_parameters('MiniMax-H3-Image', {'n': 5}, gateway)
        number = next(row for row in result['checks'] if row['field'] == 'n')
        self.assertEqual(number['state'], 'conflict')
        self.assertEqual(adapt_parameters('MiniMax-H3-Image', {'n': 4}, gateway)['params']['n'], 4)

    def test_minimax_rejects_invalid_official_format_even_if_declared_by_gateway(self):
        gateway = {'parameter_protocol': 'minimax-native', 'capabilities': {'output_format': ['gif']}}
        result = adapt_parameters('MiniMax-H3-Image', {'output_format': 'gif'}, gateway)
        self.assertNotIn('output_format', result['params'])
        self.assertIn(('output_format', 'conflict'), [(row['field'], row['state']) for row in result['checks']])

    def test_preset_exact_size_is_not_recomputed(self):
        result = adapt_parameters('gpt-image-2.6-sunburst-tokenhub', {'size': '1024x1024'}, None)
        self.assertEqual(result['params'], {'size': '1024x1024'})
        self.assertEqual(result['display']['pixels'], '1024×1024')

    def test_raw_legacy_size_token_retains_gateway_enum_spelling(self):
        result = adapt_parameters('gateway-model', {'size': '2K'}, {'capabilities': {'size': ['2K']}})
        self.assertEqual(result['params'], {'size': '2K'})
        self.assertIsNone(result['display']['pixels'])

    def test_openai_2_6_1k_widescreen_satisfies_minimum_area(self):
        result = adapt_parameters('gpt-image-2.6-flare', {'resolution': '1K', 'ratio': '16:9'}, {})
        self.assertEqual(result['params'], {'size': '1280x720'})

    def test_flare_rejection_does_not_leak_to_a_different_tokenhub_alias(self):
        selection = {'background': 'transparent', 'output_format': 'png'}
        self.assertEqual(adapt_parameters('gpt-image-2.6-flare-tokenhub', selection, None)['params'], {'output_format': 'png'})
        result = adapt_parameters('gpt-image-2.6-flare', selection, {'route_alias': 'other-tokenhub'})
        self.assertEqual(result['params'], selection)

    def test_jpeg_conflicts_with_transparent_background_and_does_not_pass_as_default(self):
        rows = parameter_status('gpt-image-2.6-sunburst', {'background': 'transparent', 'output_format': 'jpeg'}, None)
        self.assertEqual({row['field'] for row in rows if row['state'] == 'conflict'},
                         {'background', 'output_format'})

    def test_mai_response_format_and_generation_sizes_are_not_guessed_as_edit_fields(self):
        result = adapt_parameters('mai-image-2.7', {'resolution': '2K', 'output_format': 'png'}, {})
        self.assertEqual(result['params'], {})
        self.assertEqual({row['field'] for row in result['checks'] if row['state'] == 'conflict'},
                         {'resolution', 'output_format'})

    def test_invalid_geometry_has_a_visible_conflict_and_no_payload_field(self):
        result = adapt_parameters('gpt-image-2.6-sunburst', {'ratio': '3:0'}, {})
        self.assertEqual(result['params'], {})
        self.assertEqual({row['field'] for row in result['checks'] if row['state'] == 'conflict'}, {'ratio'})

    def test_gateway_restriction_applies_to_both_groups(self):
        row = {'capabilities': {'size': ['2048x1152'], 'quality': ['low', 'high'],
               'restrictions': [{'when': {'size': '2048x1152'}, 'allow': {'quality': ['low']}}]}}
        result = adapt_parameters('gpt-image-2.6-flare', {'resolution': '2K', 'ratio': '16:9', 'quality': 'high'}, row)
        self.assertEqual({item['field'] for item in result['checks'] if item['state'] == 'conflict'},
                         {'resolution', 'ratio', 'quality'})

    def test_selection_options_expose_defaults_pixels_and_precise_alias_rejection(self):
        self.assertTrue(hasattr(parameter_adapter, 'selection_options'), '缺少分组选项接口')
        options = parameter_adapter.selection_options('gpt-image-2.6-flare-tokenhub', {'resolution': '2K'}, None)
        self.assertEqual(list(options), ['resolution', 'ratio', 'quality', 'n', 'background', 'output_format'])
        self.assertTrue(all(rows[0]['value'] is None and rows[0]['state'] == 'omitted' for rows in options.values()))
        transparency = next(row for row in options['background'] if row['value'] == 'transparent')
        self.assertEqual(transparency['state'], 'conflict')
        self.assertIn('当前路由', transparency['reason'])
        widescreen = next(row for row in options['ratio'] if row['value'] == '16:9')
        self.assertEqual(widescreen['pixels'], '2048×1152')
        self.assertEqual(widescreen['state'], 'unknown')
        self.assertIn('官方支持', widescreen['reason'])

    def test_undeclared_gateway_field_is_unknown_but_kept_for_pilot(self):
        gateway = {'id': 'gpt-image-2.6-flare', 'capabilities': {'quality': ['high']}}
        result = adapt_parameters('gpt-image-2.6-flare', {'quality': 'high', 'output_format': 'png'}, gateway)
        self.assertEqual(result['params']['quality'], 'high')
        self.assertEqual(result['params']['output_format'], 'png')
        statuses = {row['field']: row['state'] for row in parameter_status('gpt-image-2.6-flare', {'output_format': 'png'}, gateway)}
        self.assertEqual(statuses['output_format'], 'unknown')

if __name__ == '__main__': unittest.main()
