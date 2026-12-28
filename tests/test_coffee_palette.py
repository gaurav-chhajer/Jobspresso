"""Guard first-party UI sources against reintroducing the retired blue palette."""

import colorsys
from pathlib import Path
import re
import unittest


class CoffeePaletteTests(unittest.TestCase):
    def test_theme_contrast(self):
        css = Path(__file__).resolve().parents[1] / 'frontend/static/css/tokens.css'
        source = css.read_text(encoding='utf-8')

        def luminance(value):
            channels = [int(value[i:i + 2], 16) / 255 for i in (0, 2, 4)]
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                      for c in channels]
            return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        for selector in (':root', ':root[data-theme="dark"]'):
            block = source.split(selector + ' {', 1)[1].split('}', 1)[0]
            colors = dict(re.findall(r'--jp-([a-z-]+):\s*#([\da-f]{6});', block))
            pairs = [('ok', 'okbg'), ('warn', 'warnbg'), ('on-accent', 'accent'),
                     ('on-accent', 'accent-dark')]
            for background in ('bg', 'card', 'soft'):
                for text in ('ink', 'mute', 'accent', 'accent-dark', 'danger', 'control'):
                    pairs.append((text, background))
            for foreground, background in pairs:
                with self.subTest(theme=selector, foreground=foreground, background=background):
                    low, high = sorted(luminance(colors[key]) for key in (foreground, background))
                    minimum = 3 if foreground == 'control' else 4.5
                    self.assertGreaterEqual((high + 0.05) / (low + 0.05), minimum)

    def test_ui_sources_do_not_define_blue_or_violet_colors(self):
        root = Path(__file__).resolve().parents[1] / 'frontend'
        paths = [*root.joinpath('static').rglob('*.css'),
                 *root.joinpath('static').rglob('*.js'),
                 *root.joinpath('static').rglob('*.svg'),
                 *root.joinpath('templates').rglob('*.html')]
        violations = []
        for path in paths:
            source = path.read_text(encoding='utf-8')
            colors = []
            for match in re.finditer(r'#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?\b', source):
                colors.append((match[0], tuple(int(match[0][i:i+2], 16) for i in (1, 3, 5))))
            for match in re.finditer(r'rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)', source):
                colors.append((match[0], tuple(map(int, match.groups()))))
            for literal, rgb in colors:
                hue, saturation, _ = colorsys.rgb_to_hsv(*(channel / 255 for channel in rgb))
                if 175 <= hue * 360 <= 285 and saturation > .035:
                    violations.append(f'{path.relative_to(root)}: {literal}')
        self.assertEqual(violations, [])
