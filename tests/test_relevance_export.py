"""Model artifact corruption is rejected before inference, without ML imports."""

import json
import tempfile
import unittest
from pathlib import Path

from backend.job_relevance import MODEL_VERSION
from backend.qwen_relevance import ADAPTER_SHA, file_hash, validate_export


class ExportIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name)
        files = ('model.safetensors', 'config.json', 'tokenizer.json', 'tokenizer_config.json')
        for name in files:
            (self.path / name).write_bytes(b'synthetic export fixture')
        self.manifest = dict(version=MODEL_VERSION, adapter_sha256=ADAPTER_SHA,
                             files={name: file_hash(self.path / name) for name in files})
        self.save()

    def save(self):
        (self.path / 'relevance-manifest.json').write_text(json.dumps(self.manifest), encoding='utf-8')

    def test_valid_artifact_and_single_byte_corruption(self):
        validate_export(self.path)
        (self.path / 'model.safetensors').write_bytes(b'Synthetic export fixture')
        with self.assertRaisesRegex(ValueError, 'integrity'):
            validate_export(self.path)

    def test_version_incomplete_manifest_and_path_escape_fail(self):
        for field, value in (('version', 'old'), ('adapter_sha256', '0' * 64),
                             ('files', {}), ('files', dict(self.manifest['files'], **{'../outside': 'a' * 64}))):
            with self.subTest(field=field):
                original = self.manifest[field]
                self.manifest[field] = value
                self.save()
                with self.assertRaises(ValueError):
                    validate_export(self.path)
                self.manifest[field] = original

    def test_nonobject_and_oversize_manifest_fail(self):
        for text in ('[]', 'x' * 65537):
            (self.path / 'relevance-manifest.json').write_text(text, encoding='utf-8')
            with self.assertRaises(ValueError):
                validate_export(self.path)
