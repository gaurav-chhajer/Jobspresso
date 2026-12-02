"""Reference integrity, bounded loading and offline build safety."""

from copy import deepcopy
import gzip
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from backend import locations
from scripts import build_location_reference as builder


class LocationReferenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='tmp-reference-', dir=Path(__file__).parent)
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'reference.json.gz'
        self.value = dict(version=1, source_version='3.0.2', min_population=500,
                          countries=[['IN', 'IND', 'India'], ['US', 'USA', 'United States']],
                          cities=[[1, 'Pune', 'IN', '16', ['Poona']],
                                  [2, 'San Francisco', 'US', 'CA', ['SF']]],
                          us_states=['California'])

    def write(self, value):
        self.path.write_bytes(gzip.compress(json.dumps(value).encode(), mtime=0))

    def test_valid_small_reference_round_trips(self):
        self.write(self.value)
        self.assertEqual(locations._load_reference(self.path), self.value)

    def test_bundled_data_matches_the_verified_complete_source_projection(self):
        value = locations._load_reference()
        self.assertEqual((len(value['countries']), len(value['cities']), len(value['us_states'])), (252, 234908, 51))
        self.assertEqual(sum(len(row[4]) + 1 for row in value['cities']), 1418691)
        digest = hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')).hexdigest()
        self.assertEqual(digest, 'bfb81c50b852b2b0376c62cd135a229fd3cfdf4cbd91822b0f9a2c0e5758cf1d')

    def test_missing_corrupt_and_oversized_references_fail_explicitly(self):
        with self.assertRaises(FileNotFoundError):
            locations._load_reference(self.path)
        self.path.write_bytes(b'not gzip')
        with self.assertRaises(gzip.BadGzipFile):
            locations._load_reference(self.path)
        self.write(self.value)
        with patch.object(locations, 'MAX_REFERENCE_COMPRESSED_BYTES', 1):
            with self.assertRaisesRegex(ValueError, 'Compressed'):
                locations._load_reference(self.path)
        with patch.object(locations, 'MAX_REFERENCE_BYTES', 1):
            with self.assertRaisesRegex(ValueError, 'size limit'):
                locations._load_reference(self.path)

    def test_invalid_metadata_rows_and_duplicate_identifiers_are_rejected(self):
        mutations = [None, {}, dict(self.value, version=True), dict(self.value, version=2),
                     dict(self.value, source_version='unknown'), dict(self.value, min_population=15000),
                     dict(self.value, countries=None), dict(self.value, cities=[]),
                     dict(self.value, us_states=['California', 'California'])]
        for field, row in [('countries', ['IN', 'IND', 'India']), ('cities', self.value['cities'][0])]:
            value = deepcopy(self.value)
            value[field].append(deepcopy(row))
            mutations.append(value)
        for index, bad in ((0, True), (1, None), (2, 'XX'), (3, None), (4, [None]), (4, ['x' * 1001])):
            value = deepcopy(self.value)
            value['cities'][0][index] = bad
            mutations.append(value)
        for value in mutations:
            with self.subTest(value_type=type(value).__name__):
                self.write(value)
                with self.assertRaises(ValueError):
                    locations._load_reference(self.path)

    def test_runtime_matching_does_not_import_the_build_dependency(self):
        locations.geography.cache_clear()
        self.addCleanup(locations.geography.cache_clear)
        with patch.dict(sys.modules, {'geonamescache': None}):
            self.assertTrue(locations.matches('Bengaluru, India', 'India'))
            self.assertTrue(locations.matches('San Francisco, CA', 'US'))
            self.assertFalse(locations.matches('London, Canada', 'London, UK'))

    def test_generator_preserves_required_input_fields_and_rejects_wrong_version(self):
        source = MagicMock()
        source.get_countries.return_value = {
            'IN': dict(iso3='IND', name='India'), 'US': dict(iso3='USA', name='United States')}
        source.get_cities.return_value = {
            '1': dict(name='Pune', countrycode='IN', admin1code='16', alternatenames=['Poona']),
            '2': dict(name='San Francisco', countrycode='US', admin1code='CA', alternatenames=['SF'])}
        source.get_us_states.return_value = {'CA': dict(name='California')}
        factory = MagicMock(return_value=source)
        with patch.dict(sys.modules, {'geonamescache': SimpleNamespace(GeonamesCache=factory)}), \
                patch.object(builder, 'version', return_value='3.0.2'):
            self.assertEqual(builder.reference_data(), self.value)
        factory.assert_called_once_with(min_city_population=500)
        with patch.dict(sys.modules, {'geonamescache': SimpleNamespace(GeonamesCache=factory)}), \
                patch.object(builder, 'version', return_value='different'):
            with self.assertRaises(ValueError):
                builder.reference_data()

    def test_failed_generation_retains_previous_asset_and_cleans_temporary_file(self):
        self.path.write_bytes(b'previous generated asset')
        with patch.object(builder, 'reference_data', return_value=self.value), \
                patch.object(locations, 'REFERENCE_PATH', self.path), \
                patch.object(locations, 'MAX_REFERENCE_COMPRESSED_BYTES', 1):
            with self.assertRaises(ValueError):
                builder.main()
        self.assertEqual(self.path.read_bytes(), b'previous generated asset')
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_successful_generation_is_valid_and_atomic(self):
        with patch.object(builder, 'reference_data', return_value=self.value), \
                patch.object(locations, 'REFERENCE_PATH', self.path):
            self.assertEqual(builder.main(), 0)
        self.assertEqual(locations._load_reference(self.path), self.value)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
