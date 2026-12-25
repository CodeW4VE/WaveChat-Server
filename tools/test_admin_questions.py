import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class AdminQuestionTests(unittest.TestCase):
    def test_prompt_help_fits_on_one_line_at_sixty_columns(self):
        for setting in self.settings.values():
            self.assertLessEqual(len(setting['prompt_help']), 56, setting['name'])
            self.assertNotIn('\n', setting['prompt_help'])
            self.assertNotIn('\u2014', setting['prompt_help'])
            self.assertTrue(setting['help'])

    def test_token_question_explains_file_and_environment_inputs(self):
        self.assertIn('@file', self.settings['discord_token']['help'])
        self.assertIn('$VARIABLE', self.settings['discord_token']['help'])

    def test_required_link_is_an_explicit_disabled_admin_choice(self):
        self.assertIs(self.settings['require_link']['default'], False)
        self.assertEqual(self.settings['require_link']['type'], 'bool')
        self.assertEqual(self.settings['link_discord_url']['when'], 'require_link')

    def test_install_guide_has_one_next_step(self):
        self.assertEqual(len(self.manifest['guide']), 1)
        self.assertTrue(self.manifest['guide'][0].startswith('Next: w4ve run'))

    def test_question_help_is_short_and_uses_player_language(self):
        for setting in self.settings.values():
            self.assertLessEqual(len(setting['help']), 320, setting['name'])
            self.assertNotIn('canonical', setting['help'])
            self.assertNotIn('reading authority', setting['help'])

    def setUp(self):
        self.manifest = json.loads((ROOT / 'piece/w4ve.json').read_text(encoding='utf-8'))
        self.settings = {s['name']: s for s in self.manifest['settings']}

    def test_capture_channel_is_explicitly_a_community_channel(self):
        capture = self.settings['capture_channel']
        self.assertIn('WaveChat community channel', capture['title'])
        self.assertIn('not a Discord channel', capture['help'])
        self.assertEqual(capture['default'], 'general')


if __name__ == '__main__':
    unittest.main()
