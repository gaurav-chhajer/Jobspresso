"""Generate the bounded offline geographic reference from the pinned build input."""

import gzip
from importlib.metadata import version
import json
import logging
import os
from pathlib import Path
import tempfile

from backend import locations

logger = logging.getLogger(__name__)


def reference_data():
    from geonamescache import GeonamesCache
    if version('geonamescache') != locations.REFERENCE_SOURCE_VERSION:
        raise ValueError('Install the pinned geographic reference build dependency')
    source = GeonamesCache(min_city_population=500)
    value = dict(version=1, source_version=locations.REFERENCE_SOURCE_VERSION, min_population=500,
                 countries=[[code, country['iso3'], country['name']]
                            for code, country in source.get_countries().items()],
                 cities=[[int(identifier), city['name'], city['countrycode'], city['admin1code'], city['alternatenames']]
                         for identifier, city in source.get_cities().items()],
                 us_states=[state['name'] for state in source.get_us_states().values()])
    locations._validate_reference(value)
    return value


def main():
    value = reference_data()
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(raw) > locations.MAX_REFERENCE_BYTES:
        raise ValueError('Generated geographic reference exceeds its size limit')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=locations.REFERENCE_PATH.parent, prefix='location-reference-',
                                         suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            with gzip.GzipFile(fileobj=stream, filename='', mode='wb', compresslevel=9, mtime=0) as packed:
                packed.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        locations._load_reference(temporary)
        temporary.replace(locations.REFERENCE_PATH)
        logger.info('Geographic reference generated: countries=%s cities=%s compressed_bytes=%s',
                    len(value['countries']), len(value['cities']), locations.REFERENCE_PATH.stat().st_size)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return 0


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    try:
        status = main()
    except (ImportError, OSError, ValueError) as error:
        logger.error('Geographic reference generation failed: error=%s; previous asset retained', type(error).__name__)
        status = 1
    raise SystemExit(status)
