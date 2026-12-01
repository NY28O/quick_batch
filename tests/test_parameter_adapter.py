import sys
from pathlib import Path
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/batch-image/scripts'))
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

    def test_minimax_uses_model_specific_parameter_names(self):
        gateway = {'id': 'minimax-h3-image', 'capabilities': {
            'image_size': ['2048x2048'], 'aspect_ratio': ['1:1'], 'num_images': {'min': 1, 'max': 1}}}
        result = adapt_parameters('minimax-h3-image', {
            'resolution': '2K', 'ratio': '1:1', 'n': 1}, gateway)
        self.assertEqual(result['params']['image_size'], '2048x2048')
        self.assertEqual(result['params']['aspect_ratio'], '1:1')

    def test_undeclared_gateway_field_is_unknown_but_kept_for_pilot(self):
        gateway = {'id': 'gpt-image-2.6-flare', 'capabilities': {'quality': ['high']}}
        result = adapt_parameters('gpt-image-2.6-flare', {'quality': 'high', 'output_format': 'png'}, gateway)
        self.assertEqual(result['params']['quality'], 'high')
        self.assertEqual(result['params']['output_format'], 'png')
        statuses = {row['field']: row['state'] for row in parameter_status('gpt-image-2.6-flare', {'output_format': 'png'}, gateway)}
        self.assertEqual(statuses['output_format'], 'unknown')

if __name__ == '__main__': unittest.main()
